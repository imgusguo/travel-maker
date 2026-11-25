"""Optional execution-only configuration. Existing API Settings stay independent."""
import os
from pathlib import Path
from pydantic import Field,SecretStr,ValidationError,field_validator
from pydantic_settings import BaseSettings,SettingsConfigDict,SettingsError

from app.providers.adapters import Amap,StructuredChat,Tavily


class ProviderConfigurationError(RuntimeError): pass


class ProviderSettings(BaseSettings):
    model_config=SettingsConfigDict(extra='ignore',case_sensitive=False)
    llm_base_url: SecretStr | None = None
    llm_model: str | None = Field(default=None,max_length=200)
    llm_api_key: SecretStr | None = None
    tavily_api_key: SecretStr | None = None
    amap_web_service_key: SecretStr | None = None

    @field_validator('llm_base_url','llm_model','llm_api_key','tavily_api_key','amap_web_service_key',mode='before')
    @classmethod
    def optional(cls,value):
        return None if value is None or value=='' or (isinstance(value,str) and value.startswith('REPLACE_WITH')) else value

    @classmethod
    def local(cls):
        try:return cls(_env_file=os.environ.get('TM_ENV_FILE',str(Path(__file__).resolve().parents[3]/'.env')),_env_file_encoding='utf-8')
        except (ValidationError,SettingsError):raise ProviderConfigurationError('Invalid optional provider configuration') from None

    def presence(self):
        return {key.upper():bool(getattr(self,key)) for key in ('llm_base_url','llm_model','llm_api_key','tavily_api_key','amap_web_service_key')}

    def adapters(self):
        adapters={}
        if self.llm_base_url and self.llm_model and self.llm_api_key:
            adapters['model']=StructuredChat(self.llm_api_key.get_secret_value(),self.llm_base_url.get_secret_value(),self.llm_model)
        if self.tavily_api_key:
            web=Tavily(self.tavily_api_key.get_secret_value());adapters.update(search_web_guides=web,extract_web_content=web)
        if self.amap_web_service_key:
            amap=Amap(self.amap_web_service_key.get_secret_value());adapters.update(search_places=amap,get_place_details=amap,get_route=amap)
        return adapters
