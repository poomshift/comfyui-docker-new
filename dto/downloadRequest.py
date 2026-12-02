from typing import List, Optional

from pydantic import BaseModel, Field


class ComfyActionRequest(BaseModel):
    use_sage_attention: Optional[bool] = None


class TemplateResolveRequest(BaseModel):
    names: List[str] = Field(default_factory=list)


class InspectRequest(BaseModel):
    input: str
    api_key: Optional[str] = None


class DownloadItemRequest(BaseModel):
    url: str
    filename: Optional[str] = None
    directory: str = "loras"
    source: str = "huggingface"
    api_key: Optional[str] = None
    workflow_name: Optional[str] = None
    force: bool = False


class EnqueueDownloadsRequest(BaseModel):
    items: List[DownloadItemRequest] = Field(default_factory=list)


class DeleteModelRequest(BaseModel):
    relative_path: str


class RegistryInstallRequest(BaseModel):
    node_id: Optional[str] = None
    repository: Optional[str] = None
    name: Optional[str] = None
    force: bool = False


class SaveWorkflowRequest(BaseModel):
    filename: str
    workflow: dict


class OutputPathsRequest(BaseModel):
    relative_paths: List[str] = Field(default_factory=list)
