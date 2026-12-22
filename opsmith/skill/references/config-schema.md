<!-- Generated from the pydantic models by scripts/build_skill_refs.py. Do not edit. -->
# DeploymentConfig

Describes the deployment config for the repository, listing all services.

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `services` | ServiceInfo[] | no |  | A list of services identified in the repository. |
| `infra_deps` | InfrastructureDependency[] | no |  | A list of consolidated infrastructure dependencies required by all services. |
| `schema_version` | integer | no | `2` | The version of this file's schema. |
| `app_name` | string | yes |  | The name of the application. |
| `app_name_slug` | string | yes |  | The slugified name of the application. |
| `app_id` | string | null | no | `None` | The project's id, written once by setup and never changed: a state bucket's claim names it, so another project with the same app name in the same account cannot use this one's Terraform state. Delete it from a configuration copied into another repository. |
| `state_buckets` | object | no |  | The bucket each cloud account keeps this app's Terraform state in, by provider and account, such as 'AWS:123456789012'. Opsmith records the bucket it creates or finds; an entry written by hand names a bucket someone else created. |
| `environments` | DeploymentEnvironment[] | no |  | A list of deployment environments. |

## BuildSource

An image built from the repository with a Dockerfile.

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `kind` | string | no | `build` | Always 'build'. |
| `context` | string | no | `.` | The build context, relative to the repository root. |
| `dockerfile` | string | null | no | `None` | The Dockerfile to build with. Defaults to .opsmith/docker/<slug>/Dockerfile. |

## DependencyTypeEnum

Enum for the different types of infrastructure dependencies.

One of: `DATABASE`, `CACHE`, `MESSAGE_QUEUE`, `SEARCH_ENGINE`

## DeploymentEnvironment

Describes a deployment environment.

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `name` | string | yes |  | The name of the environment (e.g., 'staging', 'production'). |
| `cloud_provider` | object | yes |  | Cloud provider specific details. |
| `strategy` | string | yes |  | The deployment strategy for this environment. |
| `domain_email` | string | null | no | `None` | The email for SSL certificate registration with services like Let's Encrypt. |
| `domains` | DomainInfo[] | no |  | A list of domain configurations for services. |
| `workload` | WorkloadProfile | no |  | What the environment is expected to serve, which its capacity is planned for. |

## DomainInfo

Describes a domain configuration for a service.

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `service_name_slug` | string | yes |  | The slug of the service this domain is for. |
| `domain_name` | string | yes |  | The domain name for the service. |

## EnvVarConfig

Describes an environment variable configuration for a service.

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `key` | string | yes |  | The name of the environment variable. |
| `is_secret` | boolean | no | `False` | Whether the environment variable should be treated as a secret. |
| `value` | string | null | no | `None` | The variable's value, a template resolved when the stack is rendered. A variable with a value is never asked for. |
| `default_value` | string | null | no | `None` | The default value of the environment variable, if present in the code. Offered as the default when the variable has no value and is asked for. |

## FileMount

A file written onto the machine and mounted read-only into the container.

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `path` | string | yes |  | The absolute path inside the container. |
| `content` | string | null | no | `None` | The file's content, a template. Exclusive with source. |
| `source` | string | null | no | `None` | A path under .opsmith/files/ or a recipe's files/ directory. Exclusive with content. |
| `mode` | string | no | `0644` | The file mode. |

## HealthCheck

How to tell the container is healthy.

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `http_path` | string | null | no | `None` | A path answered over HTTP. Exclusive with cmd. |
| `cmd` | string[] | null | no | `None` | A command run in the container. Exclusive with http_path. |
| `port` | integer | null | no | `None` | The port http_path is asked on. |
| `interval_s` | integer | no | `10` | Seconds between checks. |
| `timeout_s` | integer | no | `5` | Seconds a check may take. |
| `retries` | integer | no | `5` | Failures before the container is unhealthy. |
| `start_period_s` | integer | no | `30` | Seconds of grace after the container starts. |

## ImageSource

A published image, run as it is.

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `kind` | string | no | `image` | Always 'image'. |
| `image` | string | yes |  | The image name, such as 'odoo' or 'ghcr.io/org/app'. |
| `tag` | string | no | `latest` | The image tag. |
| `platforms` | string[] | no |  | The platforms the image is published for, used to choose an architecture. |

## InfrastructureDependency

Describes an infrastructure dependency for a service.

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `instance` | string | no |  | The name of this instance, unique in the configuration. Defaults to the provider value, which is what services refer to it by in depends_on. |
| `dependency_type` | DependencyTypeEnum | yes |  | The type of the infrastructure dependency. |
| `provider` | InfrastructureProviderEnum | yes |  | The specific provider of the dependency. |
| `version` | string | no | `latest` | The version of the infrastructure dependency, if identifiable. |
| `settings` | object | no |  | Provider-specific settings, such as the username, the database, or extra env. |

## InfrastructureProviderEnum

Enum for the different types of infrastructure providers.

One of: `postgresql`, `mysql`, `mongodb`, `redis`, `rabbitmq`, `kafka`, `elasticsearch`, `weaviate`, `user_choice`

## InitJob

A one-off command, such as a migration, run once a deploy's stack is up.

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `name` | string | yes |  | The job's name. |
| `command` | string[] | yes |  | The command to run. |
| `when` | string | no | `every_release` | every_release runs on env create, release and update. first_deploy runs on env create only, once per machine, so a first_deploy job added after the environment was created never runs. |

## Resources

What one instance of the service needs at light load. Scaled per environment by the capacity plan.

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `min_ram_gb` | number | yes |  | The least RAM, in GB, the service runs in. |
| `recommended_ram_gb` | number | null | no | `None` | The RAM, in GB, the service runs comfortably in. |
| `min_cpu` | number | no | `0.25` | The least CPU the service runs with. |
| `storage_gb` | number | null | no | `None` | The storage, in GB, the service's volumes need. |

## Route

A path on the service's domain that is sent to one of its ports.

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `path_prefix` | string | no | `/` | The path prefix routed to the service. |
| `port` | integer | yes |  | The container port the route reaches: service_port or one of ports. |
| `strip_prefix` | boolean | no | `False` | Whether the prefix is removed before the request reaches the service. |
| `timeout_s` | integer | null | no | `None` | The longest, in seconds, a request on this route may take: receiving the request, including an upload, and waiting for the service to respond. Unset keeps the proxy's defaults. |

## ServiceInfo

Describes a single service to be deployed.

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `name_slug` | string | no | `slug` | The unique slug for the service, e.g. python_web_service_1 |
| `source` | any | no |  | Where the service's image comes from: built from the repository, or published. |
| `service_type` | ServiceTypeEnum | yes |  | The type of the service. WEB_SERVICE: a container that listens on a port and serves requests, whether it is exposed through routes or only reached by other services - an internal API is a WEB_SERVICE, and so is an app such as Next.js or Nuxt that renders on a server. WORKER: a container that listens on no port, such as a queue consumer or a scheduler. STATIC_SITE: built into static files and served from a CDN, with no container. |
| `language` | string | null | no | `None` | The primary programming language of the service. Required when the service is built. |
| `language_version` | string | null | no | `None` | The specific version of the language, if identifiable. |
| `framework` | string | null | no | `None` | The primary framework or library used, if any. |
| `service_port` | integer | null | no | `None` | The port the service listens on, if applicable. |
| `ports` | integer[] | no |  | Other ports the container serves besides service_port, for routes to reach. |
| `build_cmd` | string | null | no | `None` | The command to build the service, if applicable (e.g., 'npm run build'). This is required for STATIC_SITE services. |
| `build_dir` | string | null | no | `None` | The directory where build artifacts are located, relative to the repository root (e.g., 'frontend/dist'). This is required for STATIC_SITE services. |
| `build_path` | string | null | no | `None` | The path to be added to the PATH environment variable so that dependencies for the build are available (e.g., 'node_modules/.bin'). |
| `routes` | Route[] | no |  | The paths the service is reachable at from outside. A service is exposed if and only if it has routes; a WEB_SERVICE that serves at its domain has a '/' route to service_port. |
| `env_vars` | EnvVarConfig[] | no |  | A list of environment variable configurations required by the service. |
| `volumes` | VolumeMount[] | no |  | The named volumes mounted into the container. |
| `files` | FileMount[] | no |  | The files mounted into the container. |
| `command` | string[] | null | no | `None` | The command the container runs, replacing the image's. |
| `entrypoint` | string[] | null | no | `None` | The container's entrypoint, replacing the image's. |
| `healthcheck` | HealthCheck | null | no | `None` | How to tell the container is healthy. |
| `resources` | Resources | null | no | `None` | What one instance of the service needs at light load. |
| `init_jobs` | InitJob[] | no |  | One-off commands run once the stack is up and before the deploy is judged, in the order they are listed. A failing job fails the deploy. |
| `depends_on` | string[] | no |  | The service slugs and infrastructure instances this service starts after. |

## ServiceTypeEnum

Enum for the different types of services that can be deployed.

Whether a service is reachable from outside is decided by its ``routes``, not by its type;
the type says what kind of process it is.

One of: `WEB_SERVICE`, `WORKER`, `STATIC_SITE`

## StateBucket

The bucket one cloud account keeps an app's Terraform state in, as ``state_buckets`` records it.

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `bucket` | string | yes |  | The bucket's name. |
| `region` | string | yes |  | Where the bucket is: the AWS region of an S3 bucket, the location of a GCS bucket. |

## VolumeMount

A named volume mounted into the container.

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `name` | string | yes |  | The volume name: lower-case letters, digits and underscores; unique. |
| `path` | string | yes |  | The absolute path inside the container. |
| `backup` | boolean | no | `False` | Whether the volume is backed up. |

## WorkloadProfile

What an environment is expected to serve. Per environment, because staging and production
differ.

It holds only what a person stated. A field left empty is never filled in: the capacity
estimate assumes a figure for it, and the plan shows that assumption instead.

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `scale` | string | no | `small` | How many people use the application on a busy day: small is up to 100, medium about 1,000, large about 10,000, xlarge 100,000 or more. |
| `availability` | string | no | `single` | single: brief downtime during deploys and restarts is fine. high: the environment must keep serving if a machine fails. |
| `peak_requests_per_second` | number | null | no | `None` | The request rate at the busiest moment, across every route. For load that comes from machines - webhooks, API clients - rather than from people. |
