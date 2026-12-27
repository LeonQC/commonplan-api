mock_provider "aws" {
  mock_data "aws_availability_zones" {
    defaults = { names = ["us-east-1a", "us-east-1b"] }
  }
  mock_resource "aws_db_instance" {
    defaults = {
      master_user_secret = [{ secret_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:test" }]
    }
  }
}

variables {
  account_id      = "123456789012"
  zone_id         = "Z000EXAMPLE"
  domain          = "staging.example.com"
  certificate_arn = "arn:aws:acm:us-east-1:123456789012:certificate/test"
  ingress_cidrs   = ["203.0.113.2/32"]
}

run "infrastructure_only" {
  command = plan
  assert {
    condition     = length(aws_ecs_task_definition.task) == 0 && length(aws_ecs_service.app) == 0
    error_message = "A first infrastructure-only apply must not run any application tasks."
  }
  assert {
    condition     = !aws_db_instance.staging.publicly_accessible && !aws_db_instance.staging.multi_az
    error_message = "The disposable database must stay private and Single-AZ."
  }
  assert {
    condition     = length(aws_db_parameter_group.cdc) == 0 && length(aws_cloudwatch_metric_alarm.wal) == 0 && !contains(keys(aws_secretsmanager_secret.app), "debezium")
    error_message = "CDC must be opt-in, including replication and secret creation."
  }
}

run "release_starts_disabled" {
  command = plan
  variables {
    images = {
      api       = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/api@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      auth      = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/auth@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      bff       = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/bff@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
      rag       = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/rag@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
      ingestion = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/ingestion@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
      gateway   = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/gateway@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
    }
  }
  assert {
    condition     = length(aws_ecs_task_definition.task) == 8 && alltrue([for service in aws_ecs_service.app : service.desired_count == 0])
    error_message = "The release must register setup tasks without starting services."
  }
  assert {
    condition     = toset(keys(aws_ecs_service.app)) == toset(["api", "bff", "auth", "rag"]) && toset(keys(aws_lb_target_group.service)) == toset(["bff", "auth"])
    error_message = "Only BFF and restricted Auth routes may be public."
  }
  assert {
    condition     = aws_amplify_app.web.platform == "WEB" && !contains(keys(aws_route53_record.service), "web")
    error_message = "Web must be served by Amplify, not the ALB."
  }
  assert {
    condition     = alltrue([for service in aws_ecs_service.app : !one(service.network_configuration).assign_public_ip])
    error_message = "Staging tasks must not receive public IP addresses."
  }
}

run "reject_start_without_release" {
  command = plan
  variables {
    start_services = true
  }
  expect_failures = [terraform_data.guardrails]
}

run "reject_ingestion_without_dependencies" {
  command = plan
  variables {
    enable_ingestion = true
  }
  expect_failures = [terraform_data.guardrails]
}

run "ingestion_stays_private" {
  command = plan
  variables {
    enable_ingestion = true
    kafka_bootstrap  = "broker.example.test:9093"
    tei_openai_url   = "https://tei.example.test/v1"
    images = {
      api       = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/api@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      auth      = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/auth@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      bff       = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/bff@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      rag       = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/rag@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      ingestion = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/ingestion@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      gateway   = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/gateway@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    }
  }
  assert {
    condition     = toset(keys(aws_ecs_service.app)) == toset(["api", "bff", "auth", "rag", "ingestion", "gateway"]) && toset(keys(aws_lb_target_group.service)) == toset(["bff", "auth"])
    error_message = "Ingestion and the gateway must be separate private services."
  }
  assert {
    condition     = local.service_env.ingestion.EVENT_BUS_SECURITY_PROTOCOL == "SSL" && local.service_env.ingestion.EVENT_BUS_BOOTSTRAP_SERVERS == var.kafka_bootstrap
    error_message = "External brokers must keep TLS."
  }
}

run "fargate_broker_only" {
  command = plan
  variables {
    kafka_mode     = "fargate"
    start_services = true
    images = {
      api       = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/api@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      auth      = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/auth@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      bff       = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/bff@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      rag       = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/rag@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      ingestion = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/ingestion@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      gateway   = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/gateway@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    }
  }
  assert {
    condition     = aws_ecs_service.app["kafka"].desired_count == 1 && !one(aws_ecs_service.app["kafka"].network_configuration).assign_public_ip && length(aws_ecs_service.app["kafka"].load_balancer) == 0 && aws_ecs_service.app["kafka"].deployment_maximum_percent == 100
    error_message = "A single broker must be private and never overlap during replacement."
  }
  assert {
    condition     = !contains(keys(aws_vpc_security_group_ingress_rule.postgres), "kafka") && !contains(keys(aws_iam_role_policy.secrets), "kafka") && !contains(keys(aws_vpc_security_group_ingress_rule.internal), "worker_kafka") && !contains(keys(aws_ecs_service.app), "ingestion")
    error_message = "The standalone broker must not have database, secret or worker access."
  }
  assert {
    condition     = output.kafka.bootstrap_servers == "kafka.commonplan-key22.internal:9092" && local.kafka_env.KAFKA_ADVERTISED_LISTENERS == "PLAINTEXT://${output.kafka.bootstrap_servers}" && local.kafka_env.KAFKA_CONTROLLER_QUORUM_VOTERS == "1@127.0.0.1:9093"
    error_message = "Clients need the stable Cloud Map name, not the broker's loopback interface."
  }
}

run "fargate_ingestion" {
  command = plan
  variables {
    kafka_mode                  = "fargate"
    enable_ingestion            = true
    kafka_cdc_security_group_id = "sg-0123456789abcdef0"
    tei_openai_url              = "https://tei.example.test/v1"
    images = {
      api       = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/api@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      auth      = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/auth@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      bff       = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/bff@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      rag       = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/rag@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      ingestion = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/ingestion@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      gateway   = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/gateway@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    }
  }
  assert {
    condition     = local.service_env.ingestion.EVENT_BUS_BOOTSTRAP_SERVERS == output.kafka.bootstrap_servers && local.service_env.ingestion.EVENT_BUS_SECURITY_PROTOCOL == "PLAINTEXT" && aws_vpc_security_group_ingress_rule.internal["worker_kafka"].from_port == 9092 && one(aws_vpc_security_group_ingress_rule.kafka_cdc).referenced_security_group_id == var.kafka_cdc_security_group_id
    error_message = "Only the worker and the dedicated CDC group may access the private broker."
  }
  assert {
    condition     = aws_ecs_service.app["kafka"].desired_count == 0 && !contains(keys(aws_lb_target_group.service), "kafka")
    error_message = "The first apply must not start or expose Kafka."
  }
}

run "reject_fargate_without_cdc" {
  command = plan
  variables {
    kafka_mode       = "fargate"
    enable_ingestion = true
    tei_openai_url   = "https://tei.example.test/v1"
  }
  expect_failures = [terraform_data.guardrails]
}

run "reject_mixed_brokers" {
  command = plan
  variables {
    kafka_mode      = "fargate"
    kafka_bootstrap = "broker.example.test:9093"
  }
  expect_failures = [terraform_data.guardrails]
}

run "private_fargate_cdc" {
  command = plan
  variables {
    kafka_mode       = "fargate"
    debezium_mode    = "fargate"
    start_services   = true
    enable_ingestion = true
    tei_openai_url   = "https://tei.example.test/v1"
    images = {
      api       = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/api@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      auth      = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/auth@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      bff       = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/bff@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      rag       = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/rag@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      ingestion = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/ingestion@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      gateway   = "123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/gateway@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    }
  }
  override_resource {
    target          = aws_db_instance.staging
    override_during = plan
    values = {
      address            = "rds.example.test"
      master_user_secret = [{ secret_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:test" }]
    }
  }
  assert {
    condition     = aws_ecs_service.app["debezium"].desired_count == 1 && aws_ecs_service.app["debezium"].launch_type == "FARGATE" && !one(aws_ecs_service.app["debezium"].network_configuration).assign_public_ip && length(aws_ecs_service.app["debezium"].load_balancer) == 0 && !contains(keys(aws_ecs_service.app), "cdc-init") && contains(keys(aws_ecs_task_definition.task), "cdc-init")
    error_message = "Connect runs as a private service; the initializer is a separate one-shot task."
  }
  assert {
    condition     = aws_vpc_security_group_ingress_rule.internal["cdc_admin"].from_port == 8083 && aws_vpc_security_group_ingress_rule.internal["cdc_kafka"].from_port == 9092 && contains(keys(aws_vpc_security_group_ingress_rule.postgres), "debezium") && !contains(keys(aws_vpc_security_group_ingress_rule.postgres), "cdc-init") && length(aws_vpc_security_group_ingress_rule.kafka_cdc) == 0 && !contains(keys(aws_vpc_security_group_egress_rule.tasks), "debezium")
    error_message = "Only the initializer may manage Connect. CDC should use private routes to Kafka and RDS."
  }
  assert {
    condition     = local.cdc_tasks.debezium.env.BOOTSTRAP_SERVERS == output.kafka.bootstrap_servers && local.connector["database.hostname"] == "rds.example.test" && local.connector["database.user"] == "commonplan_cdc" && local.connector["database.password"] == "$${env:CDC_DATABASE_PASSWORD}" && local.connector["table.include.list"] == "public.outbox_events" && local.connector["transforms.outbox.route.topic.replacement"] == "commonplan.knowledge.v1"
    error_message = "Keep the outbox contract and use a runtime secret reference, not local credentials."
  }
  assert {
    condition     = length(local.cdc_tasks["cdc-init"].secrets) == 0 && !contains(keys(aws_iam_role_policy.secrets), "cdc-init") && length(local.role_secrets.debezium) == 1 && one(aws_db_parameter_group.cdc[0].parameter).value == "1" && aws_cloudwatch_metric_alarm.wal[0].metric_name == "OldestReplicationSlotLag"
    error_message = "Use a dedicated secret, enable logical replication and watch retained WAL."
  }
}

run "reject_mixed_cdc" {
  command = plan
  variables {
    kafka_mode                  = "fargate"
    debezium_mode               = "fargate"
    enable_ingestion            = true
    kafka_cdc_security_group_id = "sg-0123456789abcdef0"
    tei_openai_url              = "https://tei.example.test/v1"
  }
  expect_failures = [terraform_data.guardrails]
}

run "reject_cdc_with_external_broker" {
  command = plan
  variables {
    debezium_mode    = "fargate"
    enable_ingestion = true
    kafka_bootstrap  = "broker.example.test:9093"
    tei_openai_url   = "https://tei.example.test/v1"
  }
  expect_failures = [terraform_data.guardrails]
}
