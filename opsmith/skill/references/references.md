# References and secret()

An env var's `value` in `deployments.yml`, and a mounted file's `content`, is a template. It can
refer to what Opsmith deploys - a database, another service, a domain - and an env var's value can
ask Opsmith to generate a secret. Opsmith resolves both when it deploys, the same way every time.
Validate after writing one: `opsmith config validate` catches a reference to something that does
not exist.

## What a value can say

A template is literal text plus `{{ }}` expressions. An expression is one reference, a literal, or
one `secret()` call. There are no filters, no operators, no method calls, and no `{% %}` blocks.

| Reference | Resolves to |
|---|---|
| `{{ infra.<instance>.host }}` | the host other containers reach the instance at |
| `{{ infra.<instance>.port }}` | its port |
| `{{ infra.<instance>.username }}` | the user to connect as |
| `{{ infra.<instance>.password }}` | that user's password, which Opsmith generated |
| `{{ infra.<instance>.database }}` | the database to use |
| `{{ infra.<instance>.url }}` | one connection URL in the provider's usual form |
| `{{ services.<name_slug>.host }}` | the host another service is reached at |
| `{{ services.<name_slug>.port }}` | that service's `service_port` |
| `{{ domains.<name_slug> }}` | the domain a routed service, or a `STATIC_SITE`, has in this environment |
| `{{ env }}` | the environment's name |
| `{{ app }}` | the app's `app_name_slug` |

`inputs` is reserved for recipe inputs. There are no recipes in this release, so a reference to
`inputs` is refused.

`<instance>` is the dependency's `instance`, which defaults to its provider. Not every provider
has every attribute:

| Provider | `url` | Has `username`, `password` | Has `database` |
|---|---|---|---|
| `postgresql` | `postgresql://user:password@host:5432/database` | yes | yes |
| `mysql` | `mysql://user:password@host:3306/database` | yes | yes |
| `mongodb` | `mongodb://user:password@host:27017/database?authSource=admin` | yes | yes |
| `rabbitmq` | `amqp://user:password@host:5672/` | yes | no |
| `redis` | `redis://host:6379` | no | no |
| `kafka` | `host:9092` | no | no |
| `elasticsearch` | `http://host:9200` | no | no |
| `weaviate` | `http://host:8080` | no | no |

The username and database default to the app's slug; set them with `settings` on the dependency.

## Which reference to write

- The code reads one URL in the provider's usual form: `{{ infra.postgresql.url }}`.
- The code needs a URL in another form, such as the `postgresql+psycopg://` scheme SQLAlchemy uses
  with psycopg 3: compose it from the parts.
- The code reads the parts separately, such as `DB_HOST` and `DB_PASSWORD`: one env var per part,
  each with its own reference.
- A value that does not depend on the environment can be written as a literal.

```yaml
schema_version: 2
app_name: Shop
app_name_slug: shop
services:
  - name_slug: api
    language: Python
    service_type: WEB_SERVICE
    service_port: 8000
    routes:
      - path_prefix: /
        port: 8000
    depends_on:
      - postgresql
      - redis
    env_vars:
      - key: DATABASE_URL
        value: "{{ infra.postgresql.url }}"
      - key: SQLALCHEMY_DATABASE_URI
        value: "postgresql+psycopg://{{ infra.postgresql.username }}:{{ infra.postgresql.password }}@{{ infra.postgresql.host }}:{{ infra.postgresql.port }}/{{ infra.postgresql.database }}"
      - key: REDIS_URL
        value: "{{ infra.redis.url }}/0"
      - key: PUBLIC_URL
        value: "https://{{ domains.api }}"
      - key: SECRET_KEY
        value: "{{ secret(50) }}"
      - key: STRIPE_API_KEY
        is_secret: true
  - name_slug: worker
    language: Python
    service_type: WORKER
    depends_on:
      - api
    env_vars:
      - key: API_BASE_URL
        value: "http://{{ services.api.host }}:{{ services.api.port }}"
infra_deps:
  - dependency_type: DATABASE
    provider: postgresql
    version: "16"
  - dependency_type: CACHE
    provider: redis
    version: "7"
environments: []
```

## secret()

`secret()` is for a value the app creates and checks itself. Opsmith generates it the first time
the environment is deployed, keeps it, and deploys the same value every time after. It is never
asked for.

| Call | Gives | For |
|---|---|---|
| `{{ secret() }}` | 32 letters and digits | most keys |
| `{{ secret(50) }}` | 50 letters and digits | Django's `SECRET_KEY` |
| `{{ secret(64, format='hex') }}` | 64 random bytes as hex | Rails' `SECRET_KEY_BASE` |
| `base64:{{ secret(32, format='base64') }}` | 32 random bytes as base64, after literal text | Laravel's `APP_KEY` |
| `{{ secret(32, format='urlsafe') }}` | 32 random bytes as URL-safe base64 | a Fernet key |

Decide by how the code uses the value, not by its name:

- **The app creates and checks it** - a framework's secret key, a JWT signing key, a session or
  encryption key, an `API_KEY` the app checks incoming requests against. Give it `secret()`.
- **Someone else issued it** - a payment provider's key, an `API_KEY` the app sends in outgoing
  calls. Give it no `value` and `is_secret: true`. Opsmith asks for it, as `envvar.<KEY>`, and
  never generates it: no generated value is ever right for it.
- **You are not sure.** Give it no `value`. Asking costs one question; generating a key someone
  else had to issue breaks the app.

Never write a secret as a literal `value`. A value is committed with `deployments.yml`.

## Two instances of one provider

Give the second its own `instance`, and refer to each by name. Each is its own instance, with its
own generated password. On `Monolithic` each runs as its own container with its own volume; the
first keeps the provider's own env keys, such as `POSTGRES_PASSWORD`, and any other instance's are
prefixed with its name, such as `ODOO_DB_POSTGRES_PASSWORD` for `odoo_db`.

```yaml
schema_version: 2
app_name: Shop
app_name_slug: shop
services:
  - name_slug: api
    language: Python
    service_type: WEB_SERVICE
    service_port: 8000
    depends_on:
      - postgresql
      - odoo_db
    env_vars:
      - key: DATABASE_URL
        value: "{{ infra.postgresql.url }}"
      - key: ODOO_DATABASE_URL
        value: "{{ infra.odoo_db.url }}"
infra_deps:
  - dependency_type: DATABASE
    provider: postgresql
    version: "16"
  - instance: odoo_db
    dependency_type: DATABASE
    provider: postgresql
    version: "16"
    settings:
      database: odoo
environments: []
```

## What validation refuses

`opsmith config validate` exits 2, with the path to the offending value, for:

- a reference to an instance, a service or an attribute that does not exist, such as
  `{{ infra.nope.url }}` or `{{ infra.redis.password }}`, and any reference to `inputs`;
- `{{ services.<name_slug>.port }}` for a service with no `service_port`, and
  `{{ domains.<name_slug> }}` for a service with no `routes`;
- a filter, an operator, a method call or a `{% %}` block;
- `secret()` beside a reference, twice in one value, or anywhere in a file's `content`, where
  there is no key to keep the value under; and a `format` other than the four above;
- one env var key declared by two services with different values.
