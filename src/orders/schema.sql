IF OBJECT_ID('dbo.Orders', 'U') IS NULL
BEGIN
    CREATE TABLE dbo.Orders (
        Id varchar(40) NOT NULL PRIMARY KEY,
        ProductId varchar(64) NOT NULL,
        ProductName nvarchar(200) NOT NULL,
        Quantity int NOT NULL CHECK (Quantity > 0),
        Total decimal(12, 2) NOT NULL,
        CreatedAt datetime2 NOT NULL DEFAULT SYSUTCDATETIME()
    );
    CREATE INDEX IX_Orders_CreatedAt ON dbo.Orders (CreatedAt DESC, Id DESC)
        INCLUDE (ProductId, Quantity, Total);
    CREATE INDEX IX_Orders_ProductName ON dbo.Orders (ProductName, CreatedAt DESC, Id DESC)
        INCLUDE (ProductId, Quantity, Total);
END;
GO
IF OBJECT_ID('dbo.Inventory', 'U') IS NULL
BEGIN
    CREATE TABLE dbo.Inventory (
        ProductId varchar(64) NOT NULL PRIMARY KEY,
        Reserved int NOT NULL DEFAULT 0
    );
    INSERT dbo.Inventory (ProductId)
    VALUES ('sku-001'), ('sku-002'), ('sku-003'), ('sku-004');
END;
