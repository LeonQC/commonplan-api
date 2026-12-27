locals {
  # Apache Kafka 4.1.1, Linux/amd64 manifest. Separate from the six application images.
  kafka_image   = "docker.io/apache/kafka@sha256:7240ff4534bd23dac2f215ba03a2d0aa9d041b45b830804bbdec3b81c2bdf479"
  kafka_address = "kafka.${local.namespace}:9092"
  kafka_env = {
    KAFKA_NODE_ID                                  = "1"
    KAFKA_PROCESS_ROLES                            = "broker,controller"
    KAFKA_LISTENERS                                = "PLAINTEXT://0.0.0.0:9092,CONTROLLER://127.0.0.1:9093"
    KAFKA_ADVERTISED_LISTENERS                     = "PLAINTEXT://${local.kafka_address}"
    KAFKA_LISTENER_SECURITY_PROTOCOL_MAP           = "PLAINTEXT:PLAINTEXT,CONTROLLER:PLAINTEXT"
    KAFKA_INTER_BROKER_LISTENER_NAME               = "PLAINTEXT"
    KAFKA_CONTROLLER_LISTENER_NAMES                = "CONTROLLER"
    KAFKA_CONTROLLER_QUORUM_VOTERS                 = "1@127.0.0.1:9093"
    KAFKA_OFFSETS_TOPIC_REPLICATION_FACTOR         = "1"
    KAFKA_TRANSACTION_STATE_LOG_REPLICATION_FACTOR = "1"
    KAFKA_TRANSACTION_STATE_LOG_MIN_ISR            = "1"
    KAFKA_GROUP_INITIAL_REBALANCE_DELAY_MS         = "0"
    KAFKA_NUM_PARTITIONS                           = "1"
    KAFKA_AUTO_CREATE_TOPICS_ENABLE                = "true"
    KAFKA_LOG_DIRS                                 = "/tmp/kraft-combined-logs"
    KAFKA_LOG_RETENTION_HOURS                      = "24"
    KAFKA_HEAP_OPTS                                = "-Xms512m -Xmx1024m"
  }
  kafka_tasks = local.fargate_kafka ? {
    kafka = {
      image_key = "kafka", role_key = "kafka", port = 9092
      env       = local.kafka_env, secrets = {}
      command   = null
    }
  } : {}
}

output "kafka" {
  value = local.fargate_kafka ? {
    bootstrap_servers = local.kafka_address
    security_protocol = "PLAINTEXT"
    security_group_id = aws_security_group.service["kafka"].id
  } : null
}
