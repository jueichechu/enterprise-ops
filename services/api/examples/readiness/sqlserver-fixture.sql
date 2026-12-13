-- Run once in an empty, dedicated EnterpriseOpsFixture database on SQL Server.
SET XACT_ABORT ON;
BEGIN TRANSACTION;
IF DB_NAME() <> N'EnterpriseOpsFixture'
    THROW 50001, 'Select the dedicated EnterpriseOpsFixture database.', 1;
EXEC(N'CREATE SCHEMA commerce');
EXEC(N'CREATE SCHEMA retail');

CREATE TABLE commerce.orders (
    tenant_id nvarchar(64) NOT NULL, environment nvarchar(32) NOT NULL,
    customer_id nvarchar(64) NOT NULL, event_time datetime2 NOT NULL
);
CREATE TABLE retail.transactions (
    customer_scope nvarchar(64) NOT NULL, stage nvarchar(32) NOT NULL,
    account_key nvarchar(64) NULL, recorded_at datetime2 NOT NULL
);
DECLARE @now datetime2 = SYSUTCDATETIME();
INSERT INTO commerce.orders VALUES
    ('northstar-commerce', 'demo', 'A01', DATEADD(minute,-5,@now)),
    ('northstar-commerce', 'demo', 'A02', DATEADD(minute,-7,@now));
INSERT INTO retail.transactions VALUES
    ('contoso-retail', 'demo', 'R01', DATEADD(minute,-75,@now)),
    ('contoso-retail', 'demo', 'R01', DATEADD(minute,-77,@now)),
    ('contoso-retail', 'demo', NULL, DATEADD(minute,-80,@now));

CREATE ROLE commerce_reader;
CREATE ROLE retail_reader;
GRANT SELECT ON OBJECT::commerce.orders TO commerce_reader;
GRANT SELECT ON OBJECT::retail.transactions TO retail_reader;
COMMIT;
