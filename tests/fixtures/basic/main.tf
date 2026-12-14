terraform {
  required_version = ">= 1.5.0"
  
  cloud {
    organization = "my-org"
    workspaces {
      name = "prod-infra"
    }
  }

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

variable "environment" {
  type    = string
  default = "production"
}

variable "app_name" {
  type    = string
  default = "myapp"
}

resource "aws_s3_bucket" "data_bucket" {
  bucket = "${var.app_name}-${var.environment}-data"
  tags = {
    Environment = var.environment
  }
}

resource "aws_iam_role" "app_role" {
  name = "${var.app_name}-execution-role"
}

resource "aws_security_group" "web_sg" {
  name        = "web-secgroup-prod"
  description = "Web security group"
}

resource "azurerm_resource_group" "rg_core" {
  name     = "rg-core-services"
  location = "westeurope"
}

resource "google_storage_bucket" "gcp_backup" {
  name     = "gcp-backup-bucket-prod"
  location = "EU"
}

resource "vault_policy" "reader" {
  name   = "secret-reader"
}
