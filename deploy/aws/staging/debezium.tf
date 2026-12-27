locals {
  # Debezium Connect 3.6, linux/amd64. Separate from the six application images.
  debezium_image = "quay.io/debezium/connect@sha256:046daaad1ee910dd1fbd6295af03fd23f67347870483cace54525d209d2f9dd3"
  cdc_host       = "debezium.${local.namespace}"
  # Reuse the local routing contract, never its database credentials.
  connector = merge(jsondecode(file("${path.module}/../../debezium/outbox-connector.json")), {
    "database.hostname"           = aws_db_instance.staging.address
    "database.dbname"             = "commonplan_api"
    "database.user"               = "commonplan_cdc"
    "database.password"           = "$${env:CDC_DATABASE_PASSWORD}"
    "database.sslmode"            = "require"
    "publication.autocreate.mode" = "disabled"
    "slot.drop.on.stop"           = "false"
  })
  cdc_tasks = { for name, spec in {
    debezium = {
      image_key = "debezium", role_key = "debezium", port = 8083
      command   = null
      secrets   = { CDC_DATABASE_PASSWORD = "${try(local.secrets.debezium, "")}:database_password::" }
      env = {
        BOOTSTRAP_SERVERS                                    = local.kafka_address
        GROUP_ID                                             = "commonplan-debezium"
        ADVERTISED_HOST_NAME                                 = local.cdc_host
        CONFIG_STORAGE_TOPIC                                 = "commonplan.connect.configs"
        OFFSET_STORAGE_TOPIC                                 = "commonplan.connect.offsets"
        STATUS_STORAGE_TOPIC                                 = "commonplan.connect.status"
        CONNECT_CONFIG_STORAGE_REPLICATION_FACTOR            = "1"
        CONNECT_OFFSET_STORAGE_REPLICATION_FACTOR            = "1"
        CONNECT_STATUS_STORAGE_REPLICATION_FACTOR            = "1"
        CONNECT_CONFIG_PROVIDERS                             = "env"
        CONNECT_CONFIG_PROVIDERS_ENV_CLASS                   = "org.apache.kafka.common.config.provider.EnvVarConfigProvider"
        CONNECT_CONFIG_PROVIDERS_ENV_PARAM_ALLOWLIST_PATTERN = "CDC_DATABASE_PASSWORD"
        KAFKA_HEAP_OPTS                                      = "-Xms256m -Xmx1024m"
      }
    }
    cdc-init = {
      image_key = "api", role_key = "cdc-init", port = null
      secrets   = {}
      env = {
        CONNECT_URL      = "http://${local.cdc_host}:8083"
        CONNECTOR_CONFIG = jsonencode(local.connector)
      }
      command = ["python", "-c", file("${path.module}/cdc_init.py")]
    }
  } : name => spec if local.fargate_cdc }
}
