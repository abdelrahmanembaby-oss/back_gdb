import duckdb
con = duckdb.connect()
con.execute("INSTALL httpfs")
con.execute("INSTALL spatial")
print("Extensions installed successfully")
con.close()
