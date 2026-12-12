"""Read Google Cloud deployment metadata without changing resources."""

import argparse
import ipaddress
import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import unquote


COMPUTE = "compute.googleapis.com"
ARTIFACTS = "artifactregistry.googleapis.com"
SECRETS = "secretmanager.googleapis.com"
REQUIRED_APIS = {COMPUTE, ARTIFACTS, SECRETS, "run.googleapis.com", "iam.googleapis.com"}
IMAGE_REFERENCE = re.compile(
    r"(?P<location>[a-z0-9-]+)-docker\.pkg\.dev/(?P<project>[^/@:\s]+)/"
    r"(?P<repository>[^/@:\s]+)/(?P<package>[^@:\s]+)@(?P<digest>sha256:[a-f0-9]{64})"
)


class Preflight:
    def __init__(self, executable, project):
        self.executable = executable
        self.project = project
        self.blocked = False

    def report(self, label, passed, detail=""):
        self.blocked |= not passed
        suffix = f" ({detail})" if detail else ""
        print(f"{'OK' if passed else 'BLOCKED'} {label}{suffix}")

    def read(self, label, *arguments, project=None):
        command = [
            self.executable, *arguments, f"--project={project or self.project}",
            "--quiet", "--format=json",
        ]
        try:
            result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=30)
            return json.loads(result.stdout)
        except FileNotFoundError:
            raise ValueError("gcloud executable not found. Set --gcloud to its path.") from None
        except (subprocess.SubprocessError, json.JSONDecodeError):
            self.report(label, False, "gcloud could not read metadata")
            return None

    def check_subnet(self, region, subnet_name):
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", subnet_name):
            self.report("Selected subnet", False, "expected a subnet name")
            return
        subnet = self.read(
            "Selected subnet", "compute", "networks", "subnets", "describe",
            subnet_name, f"--region={region}",
        )
        if subnet is None:
            return
        self.report("Subnet Private Google Access", subnet.get("privateIpGoogleAccess") is True)
        try:
            network = ipaddress.ip_network(subnet.get("ipCidrRange", ""))
        except ValueError:
            self.report("Subnet IPv4 range", False, "no IPv4 range reported")
        else:
            self.report("Subnet IPv4 range", network.version == 4 and network.prefixlen <= 26, str(network))

    def check_image(self, role, reference):
        label = f"{role} image digest"
        image = IMAGE_REFERENCE.fullmatch(reference)
        if image is None:
            self.report(label, False, "expected a digest-pinned Artifact Registry image")
            return
        version = self.read(
            label, "artifacts", "versions", "describe", image["digest"],
            f"--location={image['location']}", f"--repository={image['repository']}",
            f"--package={image['package']}", project=image["project"],
        )
        if version is not None:
            version_id = unquote(version.get("name", "").rsplit("/", 1)[-1])
            self.report(label, version_id == image["digest"])

    def check_secret(self, role, reference):
        label = f"{role} secret version"
        name, version = reference["secret"], reference["version"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", name) or not re.fullmatch(r"[1-9][0-9]*", version):
            self.report(label, False, "expected a secret ID and numeric version")
            return
        metadata = self.read(label, "secrets", "versions", "describe", version, f"--secret={name}")
        if metadata is not None:
            self.report(label, metadata.get("state") == "ENABLED", "checked metadata only")

    def check_oauth_export(self, client_file, client_id, callback):
        if client_file is None:
            self.report("OAuth callback in Google web client export", False, "supply --oauth-client")
            return
        try:
            client = json.loads(client_file.read_text(encoding="utf-8"))["web"]
            redirects = client["redirect_uris"]
            matched = (
                client["project_id"] == self.project and client["client_id"] == client_id
                and isinstance(redirects, list) and callback in redirects
            )
        except (OSError, ValueError, KeyError, TypeError):
            matched = False
        self.report("OAuth callback in Google web client export", matched)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--project", help="Inspect a project's baseline without a deployment variable file")
    mode.add_argument("--vars", type=Path, help="Terraform deployment variable file in JSON format")
    parser.add_argument("--region", help="Region for --project inventory mode")
    parser.add_argument("--oauth-client", type=Path, help="Locally saved Google Web application client export")
    parser.add_argument("--gcloud", default="gcloud", help="Path to the Google Cloud CLI")
    args = parser.parse_args()

    if args.project and not args.region:
        parser.error("--project requires --region")
    if args.vars and args.region:
        parser.error("Set the region in the deployment variable file when using --vars")

    try:
        config = json.loads(args.vars.read_text(encoding="utf-8")) if args.vars else {}
        project = config["project_id"] if args.vars else args.project
        region = config["region"] if args.vars else args.region
        prefix = config.get("name_prefix", "enterpriseops")
        if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project):
            raise ValueError("Invalid Google Cloud project ID.")
        if not re.fullmatch(r"[a-z][a-z0-9-]{1,18}[a-z0-9]", prefix):
            raise ValueError("Invalid Cloud Run name prefix.")
        if not re.fullmatch(r"[a-z0-9-]+", region):
            raise ValueError("Invalid Google Cloud region.")

        check = Preflight(args.gcloud, project)
        details = check.read("Cloud project", "projects", "describe", project)
        if details is None:
            return 1
        active = details.get("lifecycleState") == "ACTIVE"
        check.report("Cloud project active", active)
        if not active:
            return 1

        number = details.get("projectNumber", "")
        if not re.fullmatch(r"[0-9]+", str(number)):
            raise ValueError("Google Cloud did not return a numeric project number.")
        callback = f"https://{prefix}-dashboard-{number}.{region}.run.app/auth/review/callback"
        port = config.get("dashboard_proxy_port")
        if port is not None:
            if type(port) is not int or not 1 <= port <= 65535 or config.get("dashboard_public") or set(
                config.get("dashboard_invokers", [])
            ).intersection({"allUsers", "allAuthenticatedUsers"}):
                raise ValueError("Private dashboard proxy configuration is invalid.")
            callback = f"http://localhost:{port}/auth/review/callback"
        print(f"Dashboard callback  {callback}")

        services = check.read("Enabled APIs", "services", "list", "--enabled")
        if services is None:
            return 1
        enabled = {service["config"]["name"] for service in services}
        for service in sorted(REQUIRED_APIS):
            check.report(service, service in enabled, "API disabled" if service not in enabled else "")

        if args.vars:
            runtime = config.get("incident_runtime")
            initializer = config.get("checkpoint_initializer")
            if initializer is not None and runtime is None:
                raise ValueError("Checkpoint initialization requires incident_runtime.")
            if COMPUTE in enabled:
                check.check_subnet(region, config["subnet_name"])
            if ARTIFACTS in enabled:
                for role in ("dashboard", "api"):
                    check.check_image(role, config["images"][role])
                if runtime is not None:
                    for role in ("supervisor", "specialist"):
                        check.check_image(role, runtime[role + "_image"])
            if SECRETS in enabled:
                secrets = config["secrets"]
                for role in ("oidc_client", "approvals", "issuer", "proposals"):
                    if role != "proposals" or secrets.get(role) is not None:
                        check.check_secret(role, secrets[role])
                if runtime is not None:
                    for role in ("service_key", "checkpoint_dsn"):
                        check.check_secret(role, runtime[role])
                if initializer is not None:
                    check.check_secret("checkpoint owner", initializer["owner_dsn"])
            check.check_oauth_export(args.oauth_client, config["oidc"]["client_id"], callback)
        else:
            if ARTIFACTS in enabled:
                repositories = check.read(
                    "Regional Docker repositories", "artifacts", "repositories", "list", f"--location={region}",
                )
                if repositories is not None:
                    print(f"Regional Docker repositories  {sum(repo.get('format') == 'DOCKER' for repo in repositories)}")
            print("Inventory mode. Supply --vars to check selected resources and the OAuth client export.")
        print("Live subnet egress, PostgreSQL grants and browser sign-in require separate verification.")
        return int(check.blocked)
    except (OSError, ValueError, TypeError, KeyError) as error:
        # Avoid echoing input data, which may come from a confidential client export.
        if type(error) is ValueError:
            print(f"Preflight input error. {error}", file=sys.stderr)
        else:
            print("Preflight could not read the deployment inputs or cloud metadata.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
