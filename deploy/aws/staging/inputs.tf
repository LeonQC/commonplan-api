terraform {
  required_version = ">= 1.7, < 2"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

variable "account_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "Supply the 12-digit staging AWS account ID."
  }
}

variable "region" {
  type    = string
  default = "us-east-1"
}

variable "name" {
  type    = string
  default = "commonplan-key22"
  validation {
    condition     = can(regex("^commonplan-[a-z0-9-]{1,12}[a-z0-9]$", var.name))
    error_message = "Use a dedicated commonplan- staging name (max 24 characters)."
  }
}

variable "zone_id" {
  description = "Existing public Route 53 zone for the three sibling hostnames."
  type        = string
}

variable "domain" {
  description = "Existing public DNS suffix, e.g. staging.example.com (no trailing dot)."
  type        = string
  validation {
    condition     = can(regex("^[a-z0-9-]+(\\.[a-z0-9-]+)+$", var.domain))
    error_message = "Supply a lowercase DNS suffix without a trailing dot."
  }
}

variable "certificate_arn" {
  description = "Existing issued ACM certificate in this region/account covering api and auth."
  type        = string
}

variable "ingress_cidrs" {
  description = "IPv4 CIDRs allowed to reach the ALB. Use your own public IP /32."
  type        = set(string)
  validation {
    condition = length(var.ingress_cidrs) > 0 && alltrue([
      for cidr in var.ingress_cidrs : can(cidrnetmask(cidr)) && try(tonumber(split("/", cidr)[1]) >= 24, false)
    ])
    error_message = "At least one IPv4 CIDR is required; allow only /24 or narrower."
  }
}

variable "images" {
  description = "Digest-pinned staging ECR images. Leave null for infrastructure only."
  type = object({
    api       = string
    auth      = string
    bff       = string
    rag       = string
    ingestion = string
    gateway   = string
  })
  default = null
  validation {
    condition = var.images == null ? true : alltrue([
      for image in values(var.images) : can(regex("^[0-9]{12}\\.dkr\\.ecr\\.[a-z0-9-]+\\.amazonaws\\.com/[a-z0-9/_-]+@sha256:[a-f0-9]{64}$", image))
    ])
    error_message = "Use private ECR URI@sha256 digests, not tags."
  }
}

variable "start_services" {
  description = "Set true only after staging secrets are seeded and the three setup tasks have succeeded."
  type        = bool
  default     = false
}

provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id]
  default_tags {
    tags = { Project = "CommonPlan", Environment = "temporary-staging", Stack = var.name }
  }
}

locals {
  hostnames = {
    web  = "app.${var.domain}"
    api  = "api.${var.domain}"
    auth = "auth.${var.domain}"
  }
  origins       = { for name, host in local.hostnames : name => "https://${host}" }
  public_ports  = { bff = 8000, auth = 8001 }
  fargate_kafka = var.kafka_mode == "fargate"
  fargate_cdc   = var.debezium_mode == "fargate"
  ports = merge(local.public_ports, { api = 8000, rag = 8002 },
    var.enable_ingestion ? { ingestion = 0, gateway = 4000 } : {},
    local.fargate_cdc ? { debezium = 8083 } : {},
  local.fargate_kafka ? { kafka = 9092 } : {})
}

variable "debezium_mode" {
  description = "Use external CDC or opt into an independent private Fargate Connect service with Fargate Kafka."
  type        = string
  default     = "external"
  validation {
    condition     = contains(["external", "fargate"], var.debezium_mode)
    error_message = "Choose external or fargate for Debezium."
  }
}

variable "enable_ingestion" {
  description = "Requires configured CDC, a private Kafka broker and a reachable pinned TEI endpoint."
  type        = bool
  default     = false
}

variable "kafka_mode" {
  description = "external uses an existing TLS broker. fargate opts into disposable, private, single-node Kafka."
  type        = string
  default     = "external"
  validation {
    condition     = contains(["external", "fargate"], var.kafka_mode)
    error_message = "Choose external or fargate."
  }
}

variable "kafka_cdc_security_group_id" {
  description = "Existing dedicated Debezium client security group in the staging VPC. Never a public CIDR."
  type        = string
  default     = null
  validation {
    condition     = var.kafka_cdc_security_group_id == null || can(regex("^sg-([0-9a-f]{8}|[0-9a-f]{17})$", var.kafka_cdc_security_group_id))
    error_message = "Use a security group ID, not an IP range."
  }
}

variable "kafka_bootstrap" {
  type    = string
  default = ""
}

variable "tei_openai_url" {
  type    = string
  default = ""
}

resource "terraform_data" "guardrails" {
  lifecycle {
    precondition {
      condition     = !var.enable_ingestion || (startswith(var.tei_openai_url, "https://") && (local.fargate_kafka ? local.fargate_cdc || var.kafka_cdc_security_group_id != null : var.kafka_bootstrap != ""))
      error_message = "Ingestion needs HTTPS TEI and either an external TLS broker or Fargate Kafka with a CDC producer."
    }
    precondition {
      condition     = !local.fargate_cdc || (local.fargate_kafka && var.enable_ingestion && var.kafka_cdc_security_group_id == null)
      error_message = "Fargate Debezium requires ingestion and Fargate Kafka, without an external CDC security group."
    }
    precondition {
      condition     = local.fargate_kafka ? var.kafka_bootstrap == "" : var.kafka_cdc_security_group_id == null
      error_message = "Do not combine external broker settings with Fargate Kafka settings."
    }
    precondition {
      condition     = !var.start_services || var.images != null
      error_message = "Configure digest-pinned images before starting services."
    }
    precondition {
      condition = var.images == null ? true : alltrue([
        for service, image in var.images :
        startswith(image, "${var.account_id}.dkr.ecr.${var.region}.amazonaws.com/${var.name}/${service}@sha256:")
      ])
      error_message = "Use the matching staging registry, region, account and service repository."
    }
    precondition {
      condition     = startswith(var.certificate_arn, "arn:aws:acm:${var.region}:${var.account_id}:certificate/")
      error_message = "Use an ACM certificate in the same account and region as the staging ALB."
    }
  }
}
