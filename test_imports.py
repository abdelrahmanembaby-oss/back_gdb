import sys
sys.stdout.reconfigure(line_buffering=True)
print("importing sqlalchemy")
import sqlalchemy
print("importing psycopg")
import psycopg
print("importing psycopg2")
try:
    import psycopg2
except Exception as e:
    print(f"psycopg2 not found: {e}")
print("importing asyncpg")
try:
    import asyncpg
except Exception as e:
    print(f"asyncpg not found: {e}")

print("Done")
