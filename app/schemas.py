from typing import List, Optional

from pydantic import BaseModel, Field


class RunOptions(BaseModel):
    region: str = "us-east-1"
    budget_usd: float = 5.0


class CreateRunRequest(BaseModel):
    repo_url: str
    options: RunOptions = Field(default_factory=RunOptions)


class AnalysisWarning(BaseModel):
    title: str
    detail: str


class Analysis(BaseModel):
    stack: str
    deployment_type: str  # "static-site" | "container-service"
    reason: str
    build_step: str
    port: int  # 0 when the app has no listening port
    env_vars: List[str]
    external_apis: List[str]
    data_stores: List[str]
    est_monthly_cost_usd: float
    warnings: List[AnalysisWarning]


class SpecConfirmation(BaseModel):
    deployment_type: Optional[str] = None
    region: Optional[str] = None


class TerraformOutput(BaseModel):
    terraform: str
    notes: str
