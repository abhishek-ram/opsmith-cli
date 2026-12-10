"""Process-wide settings, read from ``.opsmith.conf.yml``.

The file is resolved against the working directory and read once, at import time, which is why
``--src-dir`` does not move it: a run that wants the file read has to start in the project root.
"""

from typing import Optional

from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)


class OpsmithSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="OPSMITH_", yaml_file=".opsmith.conf.yml")

    deployments_dir: str = ".opsmith"
    config_filename: str = "deployments.yml"
    max_dockerfile_gen_attempts: int = 3
    #: Bounded the model's attempts at writing the compose file, which it no longer writes or
    #: repairs. Nothing reads it; it stays declared so that a ``.opsmith.conf.yml`` setting it
    #: still loads under pydantic-settings' ``extra="forbid"``.
    max_docker_compose_gen_attempts: int = 3

    #: Where Opsmith keeps what it remembers about a project: the answers an environment has
    #: given, the secrets it holds until the environment does, and the steps it has finished.
    #: Outside the repository, because none of it is authored and some of it must never be
    #: committed by any means, which an ignore rule cannot promise.
    state_dir: str = "~/.opsmith"

    #: The last place :mod:`opsmith.core.llm` looks for the model, after the option and the
    #: environment.
    model: Optional[str] = None

    #: Declared so that a key written into the file is refused with an explanation rather than
    #: crashing the import on pydantic-settings' ``extra="forbid"``. It is never used as a key.
    api_key: Optional[str] = None

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (YamlConfigSettingsSource(settings_cls),)


settings = OpsmithSettings()
