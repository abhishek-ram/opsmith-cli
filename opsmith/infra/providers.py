"""One spec per infrastructure provider: its port, image, connection URL, credentials and size.

This knowledge used to be spread across the compose snippets and the prompts, and most of it was
applied by the model: it read a snippet, invented a password and wrote a connection string. Kept
here it is data that code can read, so a reference such as ``{{ infra.postgresql.url }}`` resolves
the same way every time and for every strategy.

Two kinds of facts live in a spec. Some describe the provider itself - its port, its images, the
shape of its URL, the settings it accepts. The others are a compatibility contract with
environments that are already deployed: ``secret_env`` names the keys the version 1 compose
snippets used, because the ``.env`` on every machine deployed before schema version 2 holds the
credentials under exactly those names, and a database keeps the password it was initialised
with. ``opsmith/tests/test_providers.py`` checks both against the snippets.
"""

from typing import Dict, List, Optional
from urllib.parse import quote

from pydantic import BaseModel, Field

from opsmith.cloud_providers.base import CpuArchitectureEnum
from opsmith.core.errors import InvalidConfig
from opsmith.types import InfrastructureProviderEnum

#: The attributes a URL template may name. Each is formatted from the instance's binding.
URL_PLACEHOLDERS = ("host", "port", "username", "password", "database")


class InfraProviderSpec(BaseModel):
    """What Opsmith knows about one infrastructure provider."""

    provider: InfrastructureProviderEnum = Field(..., description="The provider this describes.")
    default_port: int = Field(..., description="The port the provider listens on in its container.")
    url_template: Optional[str] = Field(
        None,
        description=(
            "How a client connects, as a format string over host, port, username, password and"
            " database. None when the provider has no connection URL."
        ),
    )
    default_username: Optional[str] = Field(
        None,
        description=(
            "The username when the instance's settings do not name one; '{app}' is the app slug."
            " None when the provider has no users."
        ),
    )
    default_database: Optional[str] = Field(
        None,
        description=(
            "The database when the instance's settings do not name one; '{app}' is the app slug."
            " None when the provider has no databases."
        ),
    )
    secret_env: Dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Each env key the version 1 snippets held a credential under, and the binding"
            " attribute it holds: password, root_password or username."
        ),
    )
    default_ram_gb: float = Field(..., description="The RAM, in GB, one instance runs in.")
    default_cpu: float = Field(..., description="The CPU one instance runs with.")
    image: str = Field(..., description="The image repository for x86_64 machines.")
    arm64_image: Optional[str] = Field(
        None, description="The image repository for arm64 machines, when it is not the same one."
    )
    settings_keys: List[str] = Field(
        default_factory=list,
        description="The keys an instance's settings may hold for this provider.",
    )

    def image_for(self, version: str, arch: CpuArchitectureEnum) -> str:
        """
        Names the image an instance runs on a machine of one architecture.

        :param version: The instance's version, which is the image tag.
        :param arch: The architecture of the machine it runs on.
        :return: The image, as ``repository:tag``.
        """
        repository = self.image
        if arch == CpuArchitectureEnum.ARM64 and self.arm64_image is not None:
            repository = self.arm64_image
        return f"{repository}:{version}"

    def env_key_for(self, attribute: str) -> Optional[str]:
        """
        :param attribute: A binding attribute, such as "password".
        :return: The version 1 env key holding it, or None when the snippets held it nowhere.
        """
        for key, held in self.secret_env.items():
            if held == attribute:
                return key
        return None

    @property
    def url_carries_password(self) -> bool:
        """
        :return: Whether the connection URL holds the password, which makes it a secret too.
        """
        return self.url_template is not None and "{password}" in self.url_template

    def binds(self, attribute: str, settings: Dict[str, str]) -> bool:
        """
        Whether an attribute has a value for an instance of this provider.

        A reference to an attribute that binds to nothing, such as a password for redis, would
        render as nothing or as "None", so validation refuses it rather than letting it through.

        :param attribute: The binding attribute a reference reads.
        :param settings: The instance's settings, which may supply a username or a database.
        :return: Whether the attribute has a value. False for an attribute that does not exist.
        """
        if attribute in ("host", "port"):
            return True
        if attribute == "username":
            return (
                "username" in settings
                or self.default_username is not None
                or self.env_key_for("username") is not None
            )
        if attribute == "password":
            return self.env_key_for("password") is not None
        if attribute == "database":
            return "database" in settings or self.default_database is not None
        if attribute == "url":
            return self.url_template is not None
        return False

    def username_for(self, app: str) -> Optional[str]:
        """
        :param app: The app slug.
        :return: The default username with the app slug filled in, or None when there is none.
        """
        if self.default_username is None:
            return None
        return self.default_username.format(app=app)

    def database_for(self, app: str) -> Optional[str]:
        """
        :param app: The app slug.
        :return: The default database with the app slug filled in, or None when there is none.
        """
        if self.default_database is None:
            return None
        return self.default_database.format(app=app)

    def url_for(
        self,
        host: str,
        port: int,
        username: Optional[str],
        password: Optional[str],
        database: Optional[str],
    ) -> Optional[str]:
        """
        Formats the connection URL.

        The username and password are percent-encoded, because a password chosen by a person may
        hold an '@' or a '/' that would otherwise change where the URL points.

        :param host: Where the instance is reached.
        :param port: The port it is reached on.
        :param username: The username, when the provider has users.
        :param password: The password, when the provider has one.
        :param database: The database, when the provider has databases.
        :return: The URL, or None when the provider has no URL template.
        """
        if self.url_template is None:
            return None
        return self.url_template.format(
            host=host,
            port=port,
            username=quote(username or "", safe=""),
            password=quote(password or "", safe=""),
            database=database or "",
        )


#: Every provider Opsmith can run, by provider. ``user_choice`` has no spec: it is the model saying
#: it could not decide, and validation refuses it before anything needs one.
#:
#: The sizing defaults are estimates of what one instance needs at light load, for the capacity
#: estimate to start from. Elasticsearch's snippet fixes a 512 MB heap and Kafka runs a JVM, which
#: is why both start at a gigabyte.
INFRA_PROVIDER_SPECS: Dict[InfrastructureProviderEnum, InfraProviderSpec] = {
    InfrastructureProviderEnum.POSTGRESQL: InfraProviderSpec(
        provider=InfrastructureProviderEnum.POSTGRESQL,
        default_port=5432,
        url_template="postgresql://{username}:{password}@{host}:{port}/{database}",
        default_username="{app}",
        default_database="{app}",
        secret_env={"POSTGRES_PASSWORD": "password"},
        default_ram_gb=0.5,
        default_cpu=0.5,
        image="rapidfort/postgresql-official",
        arm64_image="arm64v8/postgres",
        settings_keys=["username", "database"],
    ),
    InfrastructureProviderEnum.MYSQL: InfraProviderSpec(
        provider=InfrastructureProviderEnum.MYSQL,
        default_port=3306,
        url_template="mysql://{username}:{password}@{host}:{port}/{database}",
        default_username="{app}",
        default_database="{app}",
        secret_env={"MYSQL_PASSWORD": "password", "MYSQL_ROOT_PASSWORD": "root_password"},
        default_ram_gb=0.5,
        default_cpu=0.5,
        image="rapidfort/mysql-official",
        arm64_image="arm64v8/mysql",
        settings_keys=["username", "database"],
    ),
    InfrastructureProviderEnum.MONGODB: InfraProviderSpec(
        provider=InfrastructureProviderEnum.MONGODB,
        default_port=27017,
        url_template=("mongodb://{username}:{password}@{host}:{port}/{database}?authSource=admin"),
        default_username="{app}",
        default_database="{app}",
        secret_env={
            "MONGO_INITDB_ROOT_USERNAME": "username",
            "MONGO_INITDB_ROOT_PASSWORD": "password",
        },
        default_ram_gb=0.5,
        default_cpu=0.5,
        image="rapidfort/mongodb-official",
        arm64_image="arm64v8/mongo",
        settings_keys=["username", "database"],
    ),
    InfrastructureProviderEnum.REDIS: InfraProviderSpec(
        provider=InfrastructureProviderEnum.REDIS,
        default_port=6379,
        url_template="redis://{host}:{port}",
        default_ram_gb=0.25,
        default_cpu=0.25,
        image="rapidfort/redis-official",
        arm64_image="arm64v8/redis",
    ),
    InfrastructureProviderEnum.RABBITMQ: InfraProviderSpec(
        provider=InfrastructureProviderEnum.RABBITMQ,
        default_port=5672,
        url_template="amqp://{username}:{password}@{host}:{port}/",
        default_username="{app}",
        secret_env={
            "RABBITMQ_DEFAULT_USER": "username",
            "RABBITMQ_DEFAULT_PASS": "password",
        },
        default_ram_gb=0.5,
        default_cpu=0.25,
        image="rapidfort/rabbitmq-official",
        arm64_image="arm64v8/rabbitmq",
        settings_keys=["username"],
    ),
    InfrastructureProviderEnum.KAFKA: InfraProviderSpec(
        provider=InfrastructureProviderEnum.KAFKA,
        default_port=9092,
        # A bootstrap address rather than a URL, which is what a Kafka client is given.
        url_template="{host}:{port}",
        default_ram_gb=1.0,
        default_cpu=0.5,
        image="bitnami/kafka",
    ),
    InfrastructureProviderEnum.ELASTICSEARCH: InfraProviderSpec(
        provider=InfrastructureProviderEnum.ELASTICSEARCH,
        default_port=9200,
        url_template="http://{host}:{port}",
        default_ram_gb=1.0,
        default_cpu=0.5,
        image="rapidfort/elasticsearch-official",
        arm64_image="arm64v8/elasticsearch",
    ),
    InfrastructureProviderEnum.WEAVIATE: InfraProviderSpec(
        provider=InfrastructureProviderEnum.WEAVIATE,
        default_port=8080,
        url_template="http://{host}:{port}",
        default_ram_gb=1.0,
        default_cpu=0.5,
        image="cr.weaviate.io/semitechnologies/weaviate",
    ),
}


def provider_spec(provider: InfrastructureProviderEnum) -> InfraProviderSpec:
    """
    Looks up what Opsmith knows about a provider.

    :param provider: The provider.
    :return: Its spec.
    :raises InvalidConfig: The provider has no spec, which is only ``user_choice``: the model
        could not decide, and the configuration has to name a provider before it is used.
    """
    spec = INFRA_PROVIDER_SPECS.get(provider)
    if spec is None:
        raise InvalidConfig(
            f"Provider '{provider.value}' is not one Opsmith can run.",
            hint="Replace it with a provider in deployments.yml, then run 'opsmith config validate'.",
            details={"provider": provider.value},
        )
    return spec
