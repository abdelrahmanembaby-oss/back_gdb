"""Allow `python -m scripts.gcp_cost` execution."""

from scripts.gcp_cost.main import main


if __name__ == "__main__":
    raise SystemExit(main())
