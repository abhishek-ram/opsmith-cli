"""The compose renderer: the same configuration, environment and answers always render the same stack.

Four stacks are pinned as golden files under ``golden/compose/``, one directory per case, holding
the compose file, ``traefik.yml``, and the rest of the bundle as YAML. A change to the renderer
that changes what a deployed environment would run shows up as a diff in one of them. To accept a
deliberate change, regenerate them and read the diff before committing it::

    OPSMITH_UPDATE_GOLDEN=1 uv run pytest opsmith/tests/test_compose_renderer.py

The rest are the rules a golden file would only show by accident: the renderer never generates,
it refuses what it cannot render, and it keeps the names a deployed environment's data and
credentials live under.
"""

import os
from pathlib import Path
from typing import Dict, List, Optional

import pytest
import yaml

from opsmith.cloud_providers.base import CpuArchitectureEnum
from opsmith.core.answers import read_env_file
from opsmith.core.errors import InvalidArgument, InvalidConfig
from opsmith.core.render import MissingValues
from opsmith.deployment_strategies.monolithic.compose import (
    AnswerKind,
    ComposeBundle,
    ComposeRenderer,
    compose_drops,
    compose_replicas,
    env_file_text,
    required_answers,
    services_reading,
)
from opsmith.types import (
    CapacityPlan,
    CapacityRecord,
    DependencyTypeEnum,
    DeploymentConfig,
    DeploymentEnvironment,
    DomainInfo,
    EnvVarConfig,
    FileMount,
    HealthCheck,
    ImageSource,
    InfrastructureDependency,
    InfrastructureProviderEnum,
    InitJob,
    MonolithicDeploymentState,
    Route,
    ServiceCapacity,
    ServiceInfo,
    ServiceTypeEnum,
    VirtualMachineState,
    VolumeMount,
    WorkloadProfile,
)

GOLDEN_DIR = Path(__file__).parent / "golden" / "compose"

#: Set to 1 to write the golden files from the current renderer instead of comparing against them.
UPDATE_GOLDEN = os.environ.get("OPSMITH_UPDATE_GOLDEN") == "1"

API_IMAGE = "registry.test/acme/api:latest"
WORKER_IMAGE = "registry.test/acme/worker:latest"

#: Every value the main case reads, as a deploy would have generated or asked for them.
ANSWERS = {
    "POSTGRES_PASSWORD": "pg-password-0001",
    "SECRET_KEY": "django-secret-0001",
    "STRIPE_API_KEY": "sk_test_0001",
    "LOG_LEVEL": "info",
}


def _postgres(**fields) -> InfrastructureDependency:
    """
    :param fields: Anything else to set, such as an instance name or settings.
    :return: A postgres 16 instance.
    """
    return InfrastructureDependency(
        dependency_type=DependencyTypeEnum.DATABASE,
        provider=InfrastructureProviderEnum.POSTGRESQL,
        version="16",
        **fields,
    )


def _redis() -> InfrastructureDependency:
    """
    :return: A redis 7 instance.
    """
    return InfrastructureDependency(
        dependency_type=DependencyTypeEnum.CACHE,
        provider=InfrastructureProviderEnum.REDIS,
        version="7",
    )


def _config(
    services: List[ServiceInfo], infra_deps: Optional[List[InfrastructureDependency]] = None
) -> DeploymentConfig:
    """
    :param services: The services.
    :param infra_deps: The infrastructure, none by default.
    :return: A configuration for the app 'acme'.
    """
    return DeploymentConfig(
        app_name="Acme",
        app_name_slug="acme",
        services=services,
        infra_deps=infra_deps or [],
    )


def _environment(domains: Optional[Dict[str, str]] = None) -> DeploymentEnvironment:
    """
    :param domains: Each service's domain, by slug.
    :return: An environment named dev.
    """
    return DeploymentEnvironment(
        name="dev",
        cloud_provider={"name": "AWS", "region": "us-east-1"},
        strategy="Monolithic",
        domain_email="ops@acme.test",
        domains=[
            DomainInfo(service_name_slug=slug, domain_name=domain)
            for slug, domain in (domains or {}).items()
        ],
    )


def _state(architecture: CpuArchitectureEnum = CpuArchitectureEnum.X86_64):
    """
    :param architecture: The machine's architecture.
    :return: The state of an environment with a machine of that architecture.
    """
    return MonolithicDeploymentState(
        registry_url="registry.test/acme",
        virtual_machine=VirtualMachineState(
            cpu=2,
            ram_gb=4.0,
            instance_type="t3.medium",
            architecture=architecture,
            public_ip="203.0.113.10",
            private_ip="10.0.0.10",
            user="ubuntu",
            instance_id="i-0001",
        ),
    )


def _api(**fields) -> ServiceInfo:
    """
    :param fields: Anything to set or replace.
    :return: A Django API on port 8000, served at the root of its domain.
    """
    defaults = dict(
        name_slug="api",
        service_type=ServiceTypeEnum.WEB_SERVICE,
        language="python",
        service_port=8000,
        routes=[Route(path_prefix="/", port=8000)],
    )
    defaults.update(fields)
    return ServiceInfo(**defaults)


def _main_config() -> DeploymentConfig:
    """
    :return: An API and a worker, sharing a postgres and a redis: the shape most apps have.
    """
    shared_env = [
        EnvVarConfig(key="DATABASE_URL", value="{{ infra.postgresql.url }}"),
        EnvVarConfig(key="REDIS_URL", value="{{ infra.redis.url }}"),
    ]
    return _config(
        services=[
            _api(
                env_vars=shared_env
                + [
                    EnvVarConfig(key="SECRET_KEY", value="{{ secret(50) }}"),
                    EnvVarConfig(key="STRIPE_API_KEY", is_secret=True),
                    EnvVarConfig(key="LOG_LEVEL", default_value="info"),
                ],
                healthcheck=HealthCheck(http_path="/health"),
                depends_on=["postgresql", "redis"],
            ),
            ServiceInfo(
                name_slug="worker",
                service_type=ServiceTypeEnum.WORKER,
                language="python",
                command=["celery", "-A", "acme", "worker"],
                env_vars=shared_env,
                depends_on=["postgresql", "redis"],
            ),
        ],
        infra_deps=[_postgres(), _redis()],
    )


def _render(
    config: DeploymentConfig,
    environment: Optional[DeploymentEnvironment] = None,
    state: Optional[MonolithicDeploymentState] = None,
    images: Optional[Dict[str, str]] = None,
    answers: Optional[Dict[str, str]] = None,
) -> ComposeBundle:
    """
    Renders with the main case's defaults for whatever is not given.

    :return: The bundle.
    """
    return ComposeRenderer().render(
        config,
        environment or _environment({"api": "api.acme.test"}),
        state or _state(),
        images if images is not None else {"api": API_IMAGE, "worker": WORKER_IMAGE},
        answers if answers is not None else ANSWERS,
    )


class _GoldenDumper(yaml.SafeDumper):
    """Writes a multi-line string as a literal block, so a rendered file reads as the file."""


def _represent_string(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    """
    :param dumper: The dumper.
    :param value: A string.
    :return: The string as a literal block when it spans lines, plain otherwise.
    """
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_GoldenDumper.add_representer(str, _represent_string)


def _assert_golden(case: str, bundle: ComposeBundle):
    """
    Compares a bundle with its golden files, or writes them when asked to.

    :param case: The case's directory under ``golden/compose/``.
    :param bundle: What was rendered.
    """
    rest = bundle.model_dump(mode="json", exclude={"compose_yaml", "traefik_yaml"})
    rendered = {
        "docker-compose.yml": bundle.compose_yaml,
        "traefik.yml": bundle.traefik_yaml,
        "bundle.yml": yaml.dump(rest, Dumper=_GoldenDumper, sort_keys=False, allow_unicode=True),
    }

    directory = GOLDEN_DIR / case
    for name, content in rendered.items():
        path = directory / name
        if UPDATE_GOLDEN:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        assert path.exists(), f"{path} is missing; run with OPSMITH_UPDATE_GOLDEN=1 to write it."
        assert content == path.read_text(encoding="utf-8"), f"{case}/{name} differs from golden"


# --- golden stacks ---------------------------------------------------------------------------


def test_api_worker_postgres_and_redis_render_the_golden_stack():
    """
    The stack most apps are: a routed API with a healthcheck, a worker with a command, and the
    two pieces of infrastructure both depend on. Every env var reads the env file by its own key,
    and the env file holds credentials first, then the values the configuration resolves, then
    the ones somebody gave.
    """
    _assert_golden("api_worker_postgres_redis", _render(_main_config()))


def test_an_image_only_service_with_routes_and_files_renders_the_golden_stack():
    """
    A published image needs no build and no image from the caller; its files are mounted
    read-only from files/<slug>/<n>, a written one rendered against the bindings and a copied
    one only named, and its init jobs travel with the bundle.
    """
    config = _config(
        services=[
            ServiceInfo(
                name_slug="odoo",
                source=ImageSource(image="odoo", tag="17"),
                service_type=ServiceTypeEnum.WEB_SERVICE,
                service_port=8069,
                routes=[Route(path_prefix="/", port=8069)],
                env_vars=[
                    EnvVarConfig(key="HOST", value="{{ infra.postgresql.host }}"),
                    EnvVarConfig(key="USER", value="{{ infra.postgresql.username }}"),
                    EnvVarConfig(key="PASSWORD", value="{{ infra.postgresql.password }}"),
                ],
                volumes=[VolumeMount(name="odoo_data", path="/var/lib/odoo")],
                files=[
                    FileMount(
                        path="/etc/odoo/odoo.conf",
                        content=(
                            "[options]\ndb_host = {{ infra.postgresql.host }}\n"
                            "db_user = {{ infra.postgresql.username }}\n"
                            "db_password = {{ infra.postgresql.password }}\n"
                        ),
                    ),
                    FileMount(path="/mnt/extra-addons/addons.txt", source="odoo/addons.txt"),
                ],
                init_jobs=[
                    InitJob(name="init-db", command=["odoo", "-i", "base", "--stop-after-init"])
                ],
                depends_on=["postgresql"],
            )
        ],
        infra_deps=[_postgres(settings={"username": "odoo"})],
    )

    bundle = _render(
        config,
        environment=_environment({"odoo": "erp.acme.test"}),
        images={},
        answers={"POSTGRES_PASSWORD": "pg-password-0001"},
    )

    _assert_golden("image_service_with_files", bundle)


def test_two_routes_on_one_service_render_the_golden_stack():
    """
    Each route is its own router and Traefik service, named <slug>-r<index>, so two ports of
    one container are reached separately. A route that strips its prefix gets a middleware that
    does it.
    """
    config = _config(
        services=[
            _api(
                ports=[9000],
                routes=[
                    Route(path_prefix="/", port=8000),
                    Route(path_prefix="/admin", port=9000, strip_prefix=True),
                ],
            )
        ]
    )

    _assert_golden("two_routes", _render(config, answers={}))


def test_a_route_with_a_timeout_renders_the_golden_stack():
    """
    A route allowed 600 seconds gets a serversTransport in traefik.yml and a label naming it on
    its service, and the entrypoint's own limits rise to 600 seconds, since Traefik's 60s default
    would otherwise cut the request first. The route without a timeout gets neither.
    """
    config = _config(
        services=[
            _api(
                routes=[
                    Route(path_prefix="/", port=8000),
                    Route(path_prefix="/upload", port=8000, timeout_s=600),
                ]
            )
        ]
    )

    bundle = _render(config, answers={})

    _assert_golden("route_timeout", bundle)
    traefik = yaml.safe_load(bundle.traefik_yaml)
    assert traefik["http"]["serversTransports"] == {
        "api-r1": {"forwardingTimeouts": {"responseHeaderTimeout": "600s"}}
    }
    assert traefik["entryPoints"]["websecure"]["transport"]["respondingTimeouts"] == {
        "readTimeout": "600s",
        "writeTimeout": "600s",
    }
    labels = yaml.safe_load(bundle.compose_yaml)["services"]["api"]["labels"]
    assert "traefik.http.services.api-r1.loadbalancer.serversTransport=api-r1@file" in labels
    assert not any("api-r0.loadbalancer.serversTransport" in label for label in labels)


def test_no_timeout_leaves_traefik_with_its_defaults():
    """Without a route timeout there is no transport and the entrypoint keeps Traefik's limits."""
    traefik = yaml.safe_load(_render(_main_config()).traefik_yaml)

    assert "serversTransports" not in traefik["http"]
    assert "transport" not in traefik["entryPoints"]["websecure"]


def test_a_short_timeout_leaves_the_entrypoint_alone():
    """A 30 second route is within Traefik's 60s default, so only its transport is rendered."""
    config = _config(services=[_api(routes=[Route(path_prefix="/", port=8000, timeout_s=30)])])

    traefik = yaml.safe_load(_render(config, answers={}).traefik_yaml)

    assert "api-r0" in traefik["http"]["serversTransports"]
    assert "transport" not in traefik["entryPoints"]["websecure"]


# --- purity ----------------------------------------------------------------------------------


def test_the_same_inputs_render_the_same_bundle():
    """Rendering twice from the same inputs gives byte-identical output, which a deploy relies on."""
    assert _render(_main_config()) == _render(_main_config())


def test_the_renderer_never_generates_a_value(monkeypatch):
    """
    Every way of generating a secret is made to fail. A full set of answers still renders, so the
    renderer generated nothing; a missing set fails with one error naming every missing key
    rather than inventing any of them.
    """

    def refuse(*args, **kwargs):
        """Fails the way a renderer that generated something would make this test fail."""
        raise AssertionError("the renderer generated a value")

    monkeypatch.setattr("opsmith.core.render.generate_secret", refuse)
    monkeypatch.setattr("opsmith.core.render.generate_secret_string", refuse)
    monkeypatch.setattr("opsmith.utils.generate_secret_string", refuse)

    assert _render(_main_config()).env_file["SECRET_KEY"] == "django-secret-0001"

    with pytest.raises(MissingValues) as raised:
        _render(_main_config(), answers={})
    assert raised.value.keys == sorted(
        ["POSTGRES_PASSWORD", "SECRET_KEY", "STRIPE_API_KEY", "LOG_LEVEL"]
    )


def test_a_built_service_without_an_image_is_a_missing_value():
    """The caller builds the images; a render missing one names it rather than guessing a name."""
    with pytest.raises(MissingValues) as raised:
        _render(_main_config(), images={"api": API_IMAGE})

    assert raised.value.keys == ["images.worker"]


def test_a_routed_service_without_a_domain_is_refused_before_rendering():
    """
    A route has nowhere to point without a domain, so the render stops, naming every such
    service, before any of it is rendered.
    """
    with pytest.raises(InvalidConfig) as raised:
        _render(_main_config(), environment=_environment({}))

    assert raised.value.details["services"] == ["api"]


# --- what a deployed environment keeps --------------------------------------------------------


def test_infrastructure_keeps_its_service_name_volume_and_v1_keys():
    """
    The default instance is the compose service it always was, on the volume it always used, and
    reads its password from the key the v1 env file holds it under.
    """
    compose = yaml.safe_load(_render(_main_config()).compose_yaml)

    postgres = compose["services"]["postgresql"]
    assert "postgresql-data:/var/lib/postgresql/data" in postgres["volumes"]
    assert "POSTGRES_PASSWORD=${POSTGRES_PASSWORD}" in postgres["environment"]
    assert "POSTGRES_USER=acme" in postgres["environment"]
    assert set(compose["volumes"]) == {"postgresql-data", "redis-data"}


def test_a_second_instance_stores_its_password_under_its_own_key():
    """
    A second postgres is its own compose service on its own volume. The container still reads
    POSTGRES_PASSWORD, but from the instance's own key, so the two never share a password, and
    neither publishes a port on the machine, where the two would claim the same one.
    """
    config = _config(
        services=[_api(depends_on=["postgresql", "odoo-db"])],
        infra_deps=[_postgres(), _postgres(instance="odoo-db", settings={"database": "odoo"})],
    )

    bundle = _render(
        config,
        answers={"POSTGRES_PASSWORD": "first", "ODOO_DB_POSTGRES_PASSWORD": "second"},
    )
    compose = yaml.safe_load(bundle.compose_yaml)

    second = compose["services"]["odoo-db"]
    assert "POSTGRES_PASSWORD=${ODOO_DB_POSTGRES_PASSWORD}" in second["environment"]
    assert "POSTGRES_DB=odoo" in second["environment"]
    assert "odoo-db-data:/var/lib/postgresql/data" in second["volumes"]
    assert bundle.env_file["ODOO_DB_POSTGRES_PASSWORD"] == "second"
    assert bundle.env_file["POSTGRES_PASSWORD"] == "first"
    assert "ports" not in second
    assert "ports" not in compose["services"]["postgresql"]


def test_an_arm64_machine_runs_the_arm64_images():
    """Infrastructure images follow the machine's architecture, as the v1 snippets did."""
    compose = yaml.safe_load(
        _render(_main_config(), state=_state(CpuArchitectureEnum.ARM64)).compose_yaml
    )

    assert compose["services"]["postgresql"]["image"] == "arm64v8/postgres:16"
    assert compose["services"]["redis"]["image"] == "arm64v8/redis:7"


def test_a_machine_not_yet_created_renders_for_x86_64():
    """An environment with no machine yet renders the x86_64 images, which is what most have."""
    compose = yaml.safe_load(
        _render(_main_config(), state=MonolithicDeploymentState()).compose_yaml
    )

    assert compose["services"]["postgresql"]["image"] == "rapidfort/postgresql-official:16"


def test_mysql_needs_its_root_password_and_mongodb_defaults_its_username():
    """
    MySQL's root password is generated and never referenced, so it is a value the render needs.
    MongoDB's username has a default, so a render without one uses it rather than stopping.
    """
    mysql = _config(
        services=[_api()],
        infra_deps=[
            InfrastructureDependency(
                dependency_type=DependencyTypeEnum.DATABASE,
                provider=InfrastructureProviderEnum.MYSQL,
                version="8",
            )
        ],
    )
    with pytest.raises(MissingValues) as raised:
        _render(mysql, answers={"MYSQL_PASSWORD": "pw"})
    assert raised.value.keys == ["MYSQL_ROOT_PASSWORD"]

    mongo = _config(
        services=[_api()],
        infra_deps=[
            InfrastructureDependency(
                dependency_type=DependencyTypeEnum.DATABASE,
                provider=InfrastructureProviderEnum.MONGODB,
                version="7",
            )
        ],
    )
    bundle = _render(mongo, answers={"MONGO_INITDB_ROOT_PASSWORD": "pw"})
    assert bundle.env_file["MONGO_INITDB_ROOT_USERNAME"] == "acme"
    assert "MONGO_INITDB_ROOT_USERNAME" in bundle.secret_keys


# --- the env file --------------------------------------------------------------------------------


def test_the_env_file_is_written_credentials_first():
    """
    Credentials and generated values come first, then what the configuration resolves, then what
    somebody gave; a key two services declare is written once.
    """
    assert list(_render(_main_config()).env_file) == [
        "POSTGRES_PASSWORD",
        "SECRET_KEY",
        "DATABASE_URL",
        "REDIS_URL",
        "STRIPE_API_KEY",
        "LOG_LEVEL",
    ]


def test_secret_keys_include_derived_ones():
    """
    A DATABASE_URL built from the postgres URL holds the password whatever the configuration
    says, so it is a secret, beside the infrastructure password, the generated key and the key
    the configuration marked. The redis URL carries no password and is not.
    """
    assert _render(_main_config()).secret_keys == [
        "DATABASE_URL",
        "POSTGRES_PASSWORD",
        "SECRET_KEY",
        "STRIPE_API_KEY",
    ]


def test_required_answers_says_how_each_value_comes_to_exist():
    """What a deploy has to generate, what it has to ask, and nothing the configuration resolves."""
    assert required_answers(_main_config()) == {
        "POSTGRES_PASSWORD": AnswerKind.GENERATED,
        "SECRET_KEY": AnswerKind.GENERATED,
        "STRIPE_API_KEY": AnswerKind.ASKED,
        "LOG_LEVEL": AnswerKind.ASKED,
    }


# --- container services --------------------------------------------------------------------------


def test_healthchecks_translate_to_compose():
    """
    A command runs as it is; an HTTP path is asked from inside the container on its port, with
    curl and falling back to wget. Every timing carries its unit.
    """
    config = _config(
        services=[
            _api(healthcheck=HealthCheck(http_path="/ready", port=8001)),
            ServiceInfo(
                name_slug="worker",
                service_type=ServiceTypeEnum.WORKER,
                language="python",
                healthcheck=HealthCheck(cmd=["celery", "inspect", "ping"], interval_s=30),
            ),
        ]
    )
    services = yaml.safe_load(_render(config, answers={}).compose_yaml)["services"]

    api_test = services["api"]["healthcheck"]["test"]
    assert api_test[0] == "CMD-SHELL"
    assert "curl -fsS http://localhost:8001/ready" in api_test[1]
    assert "wget -q -O /dev/null http://localhost:8001/ready" in api_test[1]
    assert services["worker"]["healthcheck"] == {
        "test": ["CMD", "celery", "inspect", "ping"],
        "interval": "30s",
        "timeout": "5s",
        "retries": 5,
        "start_period": "30s",
    }


def test_an_http_healthcheck_with_no_port_is_refused():
    """An HTTP path with neither a healthcheck port nor a service port has nowhere to be asked."""
    config = _config(
        services=[
            ServiceInfo(
                name_slug="worker",
                service_type=ServiceTypeEnum.WORKER,
                language="python",
                healthcheck=HealthCheck(http_path="/health"),
            )
        ]
    )

    with pytest.raises(InvalidConfig):
        _render(config, answers={})


def test_a_dollar_in_a_command_reaches_the_container_unchanged():
    """
    Compose would substitute $PORT from the env file; doubling it is how the container gets the
    command exactly as the configuration wrote it.
    """
    config = _config(services=[_api(command=["sh", "-c", "exec app --port $PORT"])])

    command = yaml.safe_load(_render(config, answers={}).compose_yaml)["services"]["api"]["command"]

    assert command == ["sh", "-c", "exec app --port $$PORT"]


def test_a_static_site_is_not_a_container():
    """A static site is served from a CDN, so it is neither a compose service nor an env file key."""
    config = _config(
        services=[
            _api(),
            ServiceInfo(
                name_slug="web",
                service_type=ServiceTypeEnum.STATIC_SITE,
                language="javascript",
                build_cmd="npm run build",
                build_dir="dist",
                env_vars=[EnvVarConfig(key="VITE_API_URL", default_value="/api")],
            ),
        ]
    )

    bundle = _render(config, answers={})

    assert "web" not in yaml.safe_load(bundle.compose_yaml)["services"]
    assert "VITE_API_URL" not in bundle.env_file


def test_the_rendered_file_has_the_shape_compose_accepts():
    """
    Every service key is one Compose knows - the v1 snippets' 'network' is not - and every named
    volume a service mounts is declared at the top level.
    """
    compose = yaml.safe_load(_render(_main_config()).compose_yaml)

    for name, entry in compose["services"].items():
        assert "network" not in entry, name
        for volume in entry.get("volumes", []):
            source = volume.split(":", 1)[0]
            if not source.startswith((".", "/")):
                assert source in compose["volumes"], (name, source)
    assert compose["networks"] == {"default": {"name": "acme"}}


# --- the env file ------------------------------------------------------------------------------


def test_the_env_file_reads_back_every_value_unchanged():
    """
    Every value is written so that Compose and the reader of the machine's file both take it
    literally: a dollar is not substituted, and quotes, a hash and spaces are kept.
    """
    values = {
        "PASSWORD": "pa$$word${HOME}",
        "QUOTED": 'it\'s "quoted"',
        "HASHED": "value # not a comment",
        "SPACED": "  two words  ",
        "WINDOWS_PATH": "C:\\app",
        "EMPTY": "",
        "APP_KEY": "base64:abc+/==",
    }

    assert read_env_file(env_file_text(values)) == values


@pytest.mark.parametrize("value", ["ends\\", "two\\\\in-a-row", "quote\\'d"])
def test_a_value_the_env_file_cannot_carry_unchanged_is_refused(value):
    """
    A backslash before the closing quote, another backslash or a quote is read differently by
    Compose and by the reader of the machine's file, so it is refused, naming the key, rather
    than deployed as something else.
    """
    with pytest.raises(InvalidArgument) as raised:
        env_file_text({"TOKEN": value})

    assert raised.value.details == {"key": "TOKEN"}


# --- what a first render would drop -----------------------------------------------------------


def _compose(**services) -> str:
    """
    :param services: Each compose service's entry, by name.
    :return: A compose file holding them.
    """
    return yaml.safe_dump({"services": services})


def test_a_render_that_keeps_everything_drops_nothing():
    """The same file, written another way - a map for a list, quotes, long syntax - drops nothing."""
    deployed = _compose(
        api={
            "environment": {"DATABASE_URL": "${DATABASE_URL}"},
            "volumes": [{"type": "volume", "source": "data", "target": "/data"}],
            "command": "gunicorn app:app",
            "ports": [{"published": 8080, "target": 8080}],
            "labels": ["traefik.enable=true", "traefik.http.routers.api.rule=Host(`a`)"],
        }
    )
    rendered = _compose(
        api={
            "environment": ["DATABASE_URL=${DATABASE_URL}"],
            "volumes": ["data:/data"],
            "command": ["gunicorn", "app:app"],
            "ports": ["8080:8080"],
            "labels": ["traefik.enable=true", "traefik.http.routers.api-0.rule=Host(`a`)"],
        }
    )

    assert compose_drops(deployed, rendered, {}, []) == {}


def test_every_kind_of_drop_is_listed_by_service():
    """
    Each kind the check knows - an env key, a value the env file does not hold, an env file, a
    volume, a command, an entrypoint, a port, routing, and a whole service - is listed under the
    service it is dropped from.
    """
    deployed = _compose(
        api={
            "environment": ["DATABASE_URL=postgres://inline", "INVENTED=${INVENTED}"],
            "env_file": [".env.extra"],
            "volumes": ["./uploads:/app/uploads"],
            "command": ["gunicorn", "app:app"],
            "entrypoint": "/entry.sh",
            "ports": ["9000:9000"],
            "labels": {"traefik.enable": "true"},
        },
        sidecar={"image": "busybox"},
    )
    rendered = _compose(api={"environment": ["DATABASE_URL=${DATABASE_URL}"]})

    assert compose_drops(deployed, rendered, {}, []) == {
        "api": {
            "env": ["INVENTED"],
            "env_values": ["DATABASE_URL"],
            "env_file": [".env.extra"],
            "volumes": ["./uploads:/app/uploads"],
            "command": ["gunicorn app:app"],
            "entrypoint": ["/entry.sh"],
            "ports": ["9000:9000"],
            "routing": ["traefik"],
        },
        "sidecar": {"service": ["sidecar"]},
    }


def test_an_inline_value_the_env_file_already_holds_is_kept():
    """
    A value the model wrote into the file itself is kept when the machine's env file holds it
    under the same key, because that is where the render reads it from.
    """
    deployed = _compose(api={"environment": ["DEBUG=false"]})
    rendered = _compose(api={"environment": ["DEBUG=${DEBUG}"]})

    assert compose_drops(deployed, rendered, {"DEBUG": "false"}, []) == {}
    assert compose_drops(deployed, rendered, {}, []) == {"api": {"env_values": ["DEBUG"]}}


def test_the_ports_an_infrastructure_instance_published_are_expected_to_go():
    """
    The version 1 snippets published every instance's port on the machine and the renderer does
    not, which nothing used, so it is not a drop - on an instance. On an app service it is.
    """
    deployed = _compose(postgresql={"ports": ["5432:5432"]}, api={"ports": ["5432:5432"]})
    rendered = _compose(postgresql={}, api={})

    assert compose_drops(deployed, rendered, {}, ["postgresql"]) == {
        "api": {"ports": ["5432:5432"]}
    }


def test_a_deployed_file_that_cannot_be_read_is_reported_rather_than_passed():
    """What a file holds cannot be shown to be kept when it cannot be read."""
    drops = compose_drops("services: [unclosed", _compose(api={}), {}, [])

    assert list(drops) == ["docker-compose.yml"]


# --- which services read a key ------------------------------------------------------------------


def test_every_form_compose_interpolates_counts_as_reading_the_key():
    """
    Compose substitutes ``$KEY``, ``${KEY}`` and ``${KEY}`` with a default, an error or a
    replacement after it, including one nested inside another, wherever a value is written -
    environment, command, labels - so each of them reads the key.
    """
    compose = _compose(
        braced={"environment": {"STRIPE_KEY": "${STRIPE_KEY}"}},
        bare={"command": ["run", "--key=$STRIPE_KEY"]},
        defaulted={"environment": ["KEY=${STRIPE_KEY:-none}"]},
        required={"labels": {"key": "${STRIPE_KEY?must be set}"}},
        nested={"environment": {"KEY": "${OTHER:-${STRIPE_KEY}}"}},
        unrelated={"environment": {"OTHER": "${OTHER}"}},
    )

    # The helper dumps with sorted keys, so the file lists the services alphabetically.
    assert services_reading(compose, ["STRIPE_KEY"]) == [
        "bare",
        "braced",
        "defaulted",
        "nested",
        "required",
    ]


def test_an_escaped_dollar_and_a_longer_name_read_nothing():
    """
    ``$$KEY`` is the literal text ``$KEY``, which Compose passes to the container untouched, and
    ``$KEY_ID`` names another variable entirely.
    """
    compose = _compose(
        escaped={"command": "echo $$STRIPE_KEY"},
        longer={"environment": {"ID": "${STRIPE_KEY_ID}", "ALSO": "$STRIPE_KEY_ID"}},
    )

    assert services_reading(compose, ["STRIPE_KEY"]) == []


def test_a_service_loading_the_env_file_reads_every_key():
    """
    A compose file the model wrote may load the whole env file into a service, so that service
    reads whichever key changed. Another env file is not the one being changed.
    """
    compose = _compose(
        whole={"env_file": ".env"},
        listed={"env_file": ["./.env"]},
        long_form={"env_file": [{"path": ".env", "required": False}]},
        elsewhere={"env_file": "config/app.env"},
    )

    assert services_reading(compose, ["ANYTHING"]) == ["listed", "long_form", "whole"]


def test_a_file_that_cannot_be_read_names_no_service():
    """Nothing in it can be shown to read the key."""
    assert services_reading("services: [unclosed", ["STRIPE_KEY"]) == []


def _planned(replicas: Dict[str, int]) -> MonolithicDeploymentState:
    """:return: The main case's state, with a capacity plan running these replicas."""
    state = _state()
    state.capacity_plan = CapacityRecord(
        plan=CapacityPlan(
            services={
                slug: ServiceCapacity(
                    slug=slug, replicas=count, cpu=0.5, ram_gb=0.5, bound_by="cpu", rationale="."
                )
                for slug, count in replicas.items()
            }
        ),
        workload=WorkloadProfile(),
        inputs_digest="digest",
    )
    return state


def test_a_service_the_plan_runs_more_than_once_is_rendered_with_its_replicas():
    """
    More than one replica is Compose's deploy.replicas, which Traefik balances a route across;
    one is Compose's own default and is not written, which is why the golden stacks are
    unchanged by plans.
    """
    bundle = _render(_main_config(), state=_planned({"api": 3, "worker": 1}))

    services = yaml.safe_load(bundle.compose_yaml)["services"]
    assert services["api"]["deploy"] == {"replicas": 3}
    assert "deploy" not in services["worker"]
    replicas = compose_replicas(bundle.compose_yaml)
    assert (replicas["api"], replicas["worker"], replicas["postgresql"]) == (3, 1, 1)


def test_a_service_with_volumes_runs_once_whatever_the_plan_says():
    """Two containers writing one named volume corrupt it, so the renderer never asks for two."""
    config = _main_config()
    config.services[0].volumes = [VolumeMount(name="uploads", path="/app/uploads")]

    bundle = _render(config, state=_planned({"api": 3}))

    assert "deploy" not in yaml.safe_load(bundle.compose_yaml)["services"]["api"]
