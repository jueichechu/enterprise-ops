# Workflow supervisor

The ADK supervisor authenticates the caller with the API, obtains an operation-bound delegation, and calls the incident specialist over A2A. A lost response can be recovered using the same child task ID. The supervisor never executes a rollback.

Use Python 3.11 in its own environment. Follow the [supervised walkthrough](../incident/README.md#supervisor-delegation) to run both services on loopback. The [readiness reviewer](../readiness/) receives only the assigned aggregate profile.
