import json

from aws_cdk import App
from aws_cdk.assertions import Template

from hookitagain_infra.stack import InfraStack


def _template() -> Template:
    app = App()
    stack = InfraStack(app, "dev")
    return Template.from_stack(stack)


def _function_by_handler(template: Template, handler: str) -> dict:
    functions = template.find_resources("AWS::Lambda::Function")
    matches = [
        resource
        for resource in functions.values()
        if resource["Properties"].get("Handler") == handler
    ]
    assert len(matches) == 1
    return matches[0]["Properties"]


def test_ingest_function_url_and_concurrency() -> None:
    template = _template()
    ingest = _function_by_handler(template, "hookitagain.ingest.handler.handle")
    assert ingest["MemorySize"] == 256
    assert ingest["Timeout"] == 20
    assert ingest["ReservedConcurrentExecutions"] == 5
    template.has_resource_properties(
        "AWS::Lambda::Url",
        {"AuthType": "NONE"},
    )


def test_worker_timeout_batch_and_concurrency() -> None:
    template = _template()
    worker = _function_by_handler(template, "hookitagain.worker.handler.handle")
    assert worker["MemorySize"] == 256
    assert worker["Timeout"] == 20
    assert worker["ReservedConcurrentExecutions"] == 2
    template.has_resource_properties(
        "AWS::Lambda::EventSourceMapping",
        {"BatchSize": 1},
    )


def test_reconciler_schedule_and_concurrency() -> None:
    template = _template()
    reconciler = _function_by_handler(
        template, "hookitagain.reconciler.handler.handle"
    )
    assert reconciler["ReservedConcurrentExecutions"] == 1
    assert reconciler["MemorySize"] == 256
    assert reconciler["Timeout"] == 20
    template.has_resource_properties(
        "AWS::Events::Rule",
        {"ScheduleExpression": "rate(1 minute)"},
    )


def test_github_oidc_role_trusts_main_only() -> None:
    template = _template()
    oidc_roles = [
        resource
        for resource in template.find_resources("AWS::IAM::Role").values()
        if "AssumeRoleWithWebIdentity" in json.dumps(resource)
        and "token.actions.githubusercontent.com" in json.dumps(resource)
    ]
    assert len(oidc_roles) == 1
    blob = json.dumps(oidc_roles[0])
    assert "VedantPatel04@72629546/HookItAgain@1375425722" in blob
    assert "refs/heads/main" in blob
    assert "repo:VedantPatel04/HookItAgain:ref:" not in blob
    assert "AdministratorAccess" not in blob
    assert "sts:AssumeRole" in blob


def test_secret_encryption_key_is_readable_by_runtime_lambdas() -> None:
    template = _template()
    secrets = template.find_resources("AWS::SecretsManager::Secret")
    assert len(secrets) == 2
    policies = json.dumps(template.find_resources("AWS::IAM::Policy"))
    assert "secretsmanager:GetSecretValue" in policies
    assert "SecretEncryptionKey" in policies
    assert "DatabaseUrl" in policies


def test_runtime_lambdas_have_database_fernet_and_queue_env() -> None:
    template = _template()
    handlers = (
        "hookitagain.ingest.handler.handle",
        "hookitagain.worker.handler.handle",
        "hookitagain.reconciler.handler.handle",
    )
    for handler in handlers:
        env = _function_by_handler(template, handler)["Environment"]["Variables"]
        assert "DATABASE_URL" in env
        assert "SECRET_ENCRYPTION_KEY" in env
        assert "DELIVERY_QUEUE_URL" in env
