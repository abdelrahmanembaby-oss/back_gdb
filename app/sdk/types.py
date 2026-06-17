from typing import Annotated

# AssetID is a specialized type hint that tells the platform's TaskDispatcher 
# that this parameter represents a physical data asset in the workspace.
# When a tool uses AssetID, the platform automatically looks up the
# asset's metadata (file size, format, feature count) to select the
# optimal hardware tier (CPU/RAM/SSD) for the task.
AssetID = Annotated[str, "AssetID"]
