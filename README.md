# Guardette

Guardette is a **redacting proxy layer** that sits between the REST APIs of your data sources and vendors who require access to a subset of that data. By leveraging Guardette, you can achieve **more secure and granular access control** through customizable redaction and allow-listing rules defined in a YAML file.

## Features

- **Flexible Deployment**: Run as a standalone webservice or deploy as an AWS Lambda function.
- **Redaction and Filtering**: Define precise rules to redact sensitive information or filter specific data fields.
- **Granular Access Control**: Allow or restrict access to specific parts of your APIs based on defined policies.
- **Authentication Support**: Integrate with various authentication mechanisms, including AWS Secrets Manager for secure credential management.
- **Extensible**: Easily add custom actions and authentication handlers to extend Guardette's capabilities.

## Getting Started

### Generate a policy.yml

Span will send you a config file to generate your policy.yml with, but it might look something like this:

```
{
  "sources": [
    {
      "kind": "test_hacker_news",
      "config": {}
    },
    {
      "kind": "jira_basic_auth",
      "config": {"jira_domain": "yourdomain.atlassian.net"}
    }
  ]
}
```

```
poetry run python scripts/policygen/policygen.py --config=policygen.config.json
```

Upon successful execution, a `.guardette/policy.yml` file will be created. This YAML file contains the rules that the proxy will use to enforce data access policies.

### Setup

#### Option A: Docker

1. **Build the image**

```
docker build -t guardette .
```

2. **Run the container**

Mount your policy file and pass secrets via environment variables:

```
docker run \
  -v $(pwd)/.guardette/policy.yml:/app/config/policy.yml:ro \
  -e CLIENT_SECRET=your-secret \
  -p 8000:8000 \
  guardette
```

Or using Docker Compose:

```
docker compose up
```

See `docker-compose.yml` for a complete example with all configuration options.

#### Option B: Local

1. **Install dependencies**

```
poetry install
```

2. **Set up your `.env` file** (see `.env.example`)

```
cp .env.example .env
```

3. **Run the server**

```
poetry run uvicorn main:app --reload
```

### Verify it works

```
curl -H "Authorization: secret" -H "X-Guardette-Host: hacker-news.firebaseio.com" "http://localhost:8000/v0/item/8863.json?print=pretty"
```

### Environment Variables

| Variable | Required | Default | Description |
|---|---|---|---|
| `CLIENT_SECRET` | Yes | - | Secret for authenticating requests to Guardette |
| `GUARDETTE_POLICY_PATH` | Yes | `/app/config/policy.yml` (Docker) / `.guardette/policy.yml` (local via `.env`) | Path to policy YAML file |
| `SECRET_MANAGER` | No | `default` | Secret manager backend (`default` or `aws_secret_manager`) |
| `PROXY_CLIENT_TIMEOUT_SECS` | No | `60` | Proxy request timeout in seconds |
| `SECRET_MANAGER_CACHE_TTL_SECS` | No | `120` | Secret cache TTL in seconds |
| `PSEUDONYMIZE_SALT` | No | `""` | Salt for email pseudonymization |
| `PSEUDONYMIZE_EMAIL_DOMAINS_ALLOWLIST` | No | `""` | Comma-separated domain allowlist |
| `PRESIDIO_ANALYZER_URL` | No | `http://localhost:5002` | Presidio Analyzer base URL. Used only by the `presidio_anonymize` action |
| `PRESIDIO_ANONYMIZER_URL` | No | `http://localhost:5001` | Presidio Anonymizer base URL |
| `PRESIDIO_LANGUAGE` | No | `en` | Language passed to the analyzer |
| `PRESIDIO_SCORE_THRESHOLD` | No | `0.5` | Minimum analyzer score, between `0` and `1`, for an entity to be redacted |
| `PRESIDIO_TIMEOUT_SECS` | No | `10` | Timeout for each Presidio request |
| `PRESIDIO_FAIL_MODE` | No | `closed` | `closed` replaces text with `[REDACTED]` when Presidio fails; `open` returns it unredacted |
| `PRESIDIO_PLACEHOLDER` | No | `token` | `token` replaces entities with `[REDACTED]`; `entity` uses Presidio's `<ENTITY_TYPE>` |
| `PRESIDIO_IGNORE_ENTITIES` | No | `""` | Comma-separated entity types not to redact, for example `PERSON,URL` |
| `PRESIDIO_MAX_CONCURRENCY` | No | `8` | Maximum concurrent Presidio requests per Guardette process |

### Presidio redaction

The `presidio_anonymize` action sends free text to [Microsoft Presidio](https://microsoft.github.io/presidio/) and replaces the personal data it detects. It takes `json_paths` for plain strings and `adf_paths` for Atlassian Document Format values, whose text nodes are redacted in place. Guardette does not include Presidio: run the Analyzer and Anonymizer yourself, for example the `ghcr.io/data-privacy-stack/presidio-analyzer` and `ghcr.io/data-privacy-stack/presidio-anonymizer` images, both listening on port `3000`, and set `PRESIDIO_ANALYZER_URL` and `PRESIDIO_ANONYMIZER_URL`.

Presidio is only called by policies that use `presidio_anonymize`. When they do, `GET /_guardette/ready` returns `503` while either service is unavailable; `GET /_guardette/health` does not check Presidio. With the default `PRESIDIO_FAIL_MODE=closed`, a Presidio failure never returns the original text.

## Deploying to AWS Lambda

To deploy as an AWS Lambda function, build with the Lambda Dockerfile:

```
docker build -f Dockerfile.awslambda -t guardette-lambda .
```

See [terraform/aws/README.md](terraform/aws/README.md) for full deployment instructions.

## Authentication Configuration

Guardette supports multiple authentication handlers (`basic_auth`, `bearer_token`, `gcp_service_account`, `oauth2_client_credentials`) defined in the `guardette/default_auth/` directory. When a policy specifies an auth handler, Guardette looks up the required credentials via environment variables.

### Naming Convention

Each handler declares its own required **secret keys** (fetched via the [secret manager backend](#secret-manager-backends)) and **config keys** (always read directly from the environment, never from a secret manager). Given a policy `auth` value of `<handler>` or `<handler>:<subkind>`, the environment variable for one of its keys is:

```
AUTH_<HANDLER>_[<SUBKIND>_]<KEY>
```

(all uppercased, `<SUBKIND>_` only present if your policy's `auth` value includes a subkind).

#### Handlers

| Handler | Secret keys | Config keys |
|---|---|---|
| `basic_auth` | `username`, `password` | – |
| `bearer_token` | `secret` | – |
| `gcp_service_account` | `secret` | `scopes` |
| `oauth2_client_credentials` | `client_id`, `client_secret` | `token_url` |

#### Examples

Apply the pattern above to each handler's keys to get the environment variables for a given policy `auth` value:

| Policy `auth` value | Required environment variables |
|---|---|
| `basic_auth:jira` | `AUTH_BASIC_AUTH_JIRA_USERNAME`, `AUTH_BASIC_AUTH_JIRA_PASSWORD` |
| `bearer_token:github` | `AUTH_BEARER_TOKEN_GITHUB_SECRET` |
| `gcp_service_account` (no subkind) | `AUTH_GCP_SERVICE_ACCOUNT_SECRET`, `AUTH_GCP_SERVICE_ACCOUNT_SCOPES` |
| `oauth2_client_credentials:jira` | `AUTH_OAUTH2_CLIENT_CREDENTIALS_JIRA_CLIENT_ID`, `AUTH_OAUTH2_CLIENT_CREDENTIALS_JIRA_CLIENT_SECRET`, `AUTH_OAUTH2_CLIENT_CREDENTIALS_JIRA_TOKEN_URL` |

### Secret Manager Backends

The `SECRET_MANAGER` environment variable controls how these credential values are interpreted.

#### Option 1: Environment Variables (default)

Set `SECRET_MANAGER=default` (or omit it — this is the default). Environment variables contain the **actual secret values** directly.

```
AUTH_BASIC_AUTH_JIRA_USERNAME=your_jira_username
AUTH_BASIC_AUTH_JIRA_PASSWORD=your_jira_password
```

Best for: Docker and local development.

#### Option 2: AWS Secrets Manager

Set `SECRET_MANAGER=aws_secret_manager`. Environment variables contain **ARNs** pointing to secrets in AWS Secrets Manager. Guardette fetches the actual values at runtime, with TTL-based caching controlled by `SECRET_MANAGER_CACHE_TTL_SECS`.

```
SECRET_MANAGER=aws_secret_manager
AUTH_BASIC_AUTH_JIRA_USERNAME=arn:aws:secretsmanager:us-west-2:123456789012:secret:JIRA_USERNAME
AUTH_BASIC_AUTH_JIRA_PASSWORD=arn:aws:secretsmanager:us-west-2:123456789012:secret:JIRA_PASSWORD
```

Best for: AWS Lambda deployments.

To create secrets in AWS Secrets Manager:

```bash
aws secretsmanager create-secret --name AUTH_BASIC_AUTH_JIRA_USERNAME --secret-string "your_jira_username"
aws secretsmanager create-secret --name AUTH_BASIC_AUTH_JIRA_PASSWORD --secret-string "your_jira_password"
```

For Lambda deployments, pass the ARNs via Terraform:

```hcl
variable "environment_vars" {
  default = {
    SECRET_MANAGER                       = "aws_secret_manager"
    CLIENT_SECRET                        = "arn:aws:secretsmanager:us-west-2:123456789012:secret:CLIENT_SECRET"
    PSEUDONYMIZE_SALT                    = "arn:aws:secretsmanager:us-west-2:123456789012:secret:SALT_SECRET"
    PSEUDONYMIZE_EMAIL_DOMAINS_ALLOWLIST = "example.com"
    AUTH_BASIC_AUTH_JIRA_USERNAME        = "arn:aws:secretsmanager:us-west-2:123456789012:secret:JIRA_USERNAME"
    AUTH_BASIC_AUTH_JIRA_PASSWORD        = "arn:aws:secretsmanager:us-west-2:123456789012:secret:JIRA_PASSWORD"
  }
}
```

See [terraform/aws/README.md](terraform/aws/README.md) for full deployment instructions.

### Policy Configuration

Guardette uses a policy file (`.guardette/policy.yml`) to determine how to handle incoming API requests. This file is generated using the `policygen.py` script based on the `policygen.config.json` configuration.

- **policygen.config.json**: Defines the sources and their specific configurations.
- **scripts/policygen/policygen.py**: Processes the configuration and generates the policy YAML file.

**Sample Policy Template**

Here's an example of a policy template for a Google Workspace Calendar source:

```yaml
  host: www.googleapis.com
  auth: gcp_service_account
  rules:
    - route: "GET /calendar/v3/calendars/{calendarId}"
      actions:
        - kind: redact
          json_paths:
            - "$.summary"
    - route: "GET /calendar/v3/calendars/{calendarId}/events"
      actions:
        - kind: redact
          json_paths:
            - "$..summary"
            - "$..displayName"
            - "$.items[*].summary"
        - kind: remove
          json_paths:
            - "$.items[*].attachments"
            - "$.items[*].conferenceData"
            - "$.items[*].extendedProperties"
        - kind: pseudonymize_email
          json_paths:
            - "$..email"
        - kind: filter_regex
          json_paths:
            - "$.items[*].description"
          regex_pattern: '\b(https:\/\/[^.]+\.greenhouse\.io\/[^\s]+|https://[^.]+\.ashbyhq\.com\/[^\s]+)\b'
          delimiter: " "
```

#### Jira OAuth 2.0 template options

The `jira_oauth2` source supports these optional settings in its `config` block. With none set, it generates the standard routes and redaction. The template does not expose `board/{boardId}/issue` or `statuscategory/{id}`, and scans the search, issue, changelog and remote-link responses for secret patterns such as tokens, keys and card numbers.

| Setting | Default | Effect |
|---|---|---|
| `jira_domain` | Required | Site domain, used for the `dev-status` route |
| `use_presidio` | `false` | Redact summaries, descriptions, comments, worklogs and changelog text with `presidio_anonymize`, instead of nulling descriptions. Needs Presidio (see above). With `changelog_text_field_ids` set, changelog text is nulled or kept instead |
| `include_users_search` | `true` | Expose `users/search` |
| `include_pr_links` | `true` | Set to `false` to drop the `dev-status` route and null the Development field on every issue route. Requires `development_field_id` |
| `development_field_id` | | The site's Development custom field, for example `customfield_10000` |
| `cloud_id` | | Allow only this Jira site: routes match this cloud ID only, and `accessible-resources` lists only this site. Case-insensitive |
| `changelog_text_field_ids` | | Keep changelog `fromString` and `toString` only for these field IDs, for example `["status", "customfield_10016"]`. Every other item's text is nulled, including items without a `fieldId`. Kept text isn't sent to Presidio, so values such as status names stay exact; the secret scan still applies |
| `remove_comments`, `remove_worklogs` | `false` | Null issue comments or worklogs |
| `remove_sprint_goals`, `remove_project_descriptions`, `remove_version_descriptions` | `false` | Null that free text |
| `remove_unused_user_fields` | `false` | Remove `accountType`, `timeZone` and `locale` from user objects, and `avatarUrls` from every object, including projects |
| `redact_keyword_patterns` | `[]` | Extra regex alternatives, such as organisation names, added to the secret-pattern scan |

Example:

```json
{
  "sources": [
    {
      "kind": "jira_oauth2",
      "config": {
        "jira_domain": "example.atlassian.net",
        "use_presidio": true,
        "cloud_id": "00000000-0000-0000-0000-000000000000",
        "changelog_text_field_ids": ["status", "customfield_10016"],
        "remove_comments": true
      }
    }
  ]
}
```

## Development Setup
```
brew install pre-commit
pre-commit install
poetry install
```

### Building the Wheel
```
poetry build
```

### Running Tests
```
poetry run pytest
```
