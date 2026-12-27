# The whole backend: one table, two queues, three Lambdas, a one-minute clock.
# Secrets are SSM SecureStrings created by hand (see README), never in this state.
terraform {
  required_version = ">= 1.11"
  # State lives in S3 (versioned, encrypted, private). The bucket name has the account id in it, so it's given at init:
  #   terraform init -backend-config="bucket=orbit-tfstate-<account id>"
  backend "s3" {
    key          = "orbit-sarvam/terraform.tfstate"
    region       = "ap-south-1"
    profile      = "personal"
    encrypt      = true
    use_lockfile = true
  }
  required_providers {
    aws     = { source = "hashicorp/aws", version = "~> 6.0" }
    archive = { source = "hashicorp/archive", version = "~> 2.7" }
  }
}

provider "aws" {
  region  = var.region
  profile = var.profile
  default_tags { tags = { project = local.name } }
}

# Not "orbit": that is the original bot, running in the same account.
locals { name = "orbit-sarvam" }

variable "region" { default = "ap-south-1" }
variable "profile" { default = "personal" }
variable "heartbeat_url" { default = "" } # healthchecks.io ping URL

data "aws_caller_identity" "me" {}

resource "aws_dynamodb_table" "main" {
  name         = local.name
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"
  range_key    = "sk"
  dynamic "attribute" {
    for_each = ["pk", "sk", "gsi_pk", "gsi_sk"]
    content {
      name = attribute.value
      type = "S"
    }
  }
  global_secondary_index {
    name            = "by_time"
    hash_key        = "gsi_pk"
    range_key       = "gsi_sk"
    projection_type = "ALL"
  }
  ttl {
    attribute_name = "ttl"
    enabled        = true
  }
  point_in_time_recovery { enabled = true }
}

# ---- queues ------------------------------------------------------------------

resource "aws_sqs_queue" "chat_dlq" {
  name       = "${local.name}-chat-dlq.fifo"
  fifo_queue = true
}

resource "aws_sqs_queue" "chat" {
  name                       = "${local.name}-chat.fifo"
  fifo_queue                 = true
  visibility_timeout_seconds = 660
  redrive_policy             = jsonencode({ deadLetterTargetArn = aws_sqs_queue.chat_dlq.arn, maxReceiveCount = 3 })
}

resource "aws_sqs_queue" "research_dlq" { name = "${local.name}-research-dlq" }

resource "aws_sqs_queue" "research" {
  name                       = "${local.name}-research"
  visibility_timeout_seconds = 660
  redrive_policy             = jsonencode({ deadLetterTargetArn = aws_sqs_queue.research_dlq.arn, maxReceiveCount = 2 })
}

# ---- code --------------------------------------------------------------------

data "archive_file" "code" {
  type        = "zip"
  source_dir  = "${path.module}/../build"
  output_path = "${path.module}/../build.zip"
}

resource "aws_iam_role" "fn" {
  name = "${local.name}-fn"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "lambda.amazonaws.com" }
  }] })
}

resource "aws_iam_role_policy_attachment" "logs" {
  role       = aws_iam_role.fn.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "fn" {
  role = aws_iam_role.fn.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Query"],
    Resource = [aws_dynamodb_table.main.arn, "${aws_dynamodb_table.main.arn}/index/*"] },
    { Effect = "Allow", Action = "dynamodb:DeleteItem", Resource = aws_dynamodb_table.main.arn, # only who may text it, never their data
    Condition = { "ForAllValues:StringEquals" = { "dynamodb:LeadingKeys" = ["MEMBER", "INVITE"] } } },
    { Effect = "Allow", Action = ["sqs:SendMessage", "sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"],
    Resource = [aws_sqs_queue.chat.arn, aws_sqs_queue.research.arn] },
    { Effect = "Allow", Action = "sqs:GetQueueAttributes", Resource = [aws_sqs_queue.chat_dlq.arn, aws_sqs_queue.research_dlq.arn] },
    { Effect = "Allow", Action = "ce:GetCostAndUsage", Resource = "*" }, # the admin page's AWS line
    { Effect = "Allow", Action = "ssm:GetParameter",                     # its own secrets, and the keys it shares with the original bot, but none of that bot's own
      Resource = [for n in ["${local.name}/*", "orbit/monid_api_key", "orbit/sarvam_api_key", "orbit/sarvam_calls", "orbit/sarvam_calls_key"] :
    "arn:aws:ssm:${var.region}:${data.aws_caller_identity.me.account_id}:parameter/${n}"] },
  ] })
}

locals {
  env = {
    ORBIT_TABLE    = aws_dynamodb_table.main.name
    CHAT_QUEUE     = aws_sqs_queue.chat.url
    RESEARCH_QUEUE = aws_sqs_queue.research.url
    CHAT_DLQ       = aws_sqs_queue.chat_dlq.url
    RESEARCH_DLQ   = aws_sqs_queue.research_dlq.url
    HEARTBEAT_URL  = var.heartbeat_url
  }
  fns = {
    chat     = { handler = "orbit.aws.worker", timeout = 600 }
    research = { handler = "orbit.aws.worker", timeout = 600 }
    clock    = { handler = "orbit.aws.tick", timeout = 55 }
    webhook  = { handler = "orbit.aws.webhook", timeout = 15 }
  }
}

resource "aws_lambda_function" "fn" {
  for_each         = local.fns
  function_name    = "${local.name}-${each.key}"
  role             = aws_iam_role.fn.arn
  runtime          = "python3.13"
  architectures    = ["arm64"]
  memory_size      = 512
  handler          = each.value.handler
  timeout          = each.value.timeout
  filename         = data.archive_file.code.output_path
  source_code_hash = data.archive_file.code.output_base64sha256
  environment { variables = local.env }
}

resource "aws_cloudwatch_log_group" "fn" {
  for_each          = local.fns
  name              = "/aws/lambda/${local.name}-${each.key}"
  retention_in_days = 30
}

resource "aws_lambda_event_source_mapping" "chat" {
  event_source_arn = aws_sqs_queue.chat.arn
  function_name    = aws_lambda_function.fn["chat"].arn
  batch_size       = 1
}

resource "aws_lambda_event_source_mapping" "research" {
  event_source_arn = aws_sqs_queue.research.arn
  function_name    = aws_lambda_function.fn["research"].arn
  batch_size       = 1
}

# Telegram posts here. Public on purpose: the handler checks Telegram's secret header, then that it's the owner or someone they invited.
resource "aws_lambda_function_url" "webhook" {
  function_name      = aws_lambda_function.fn["webhook"].function_name
  authorization_type = "NONE"
}

resource "aws_lambda_permission" "webhook_url" {
  statement_id           = "public-url"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.fn["webhook"].function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "webhook_invoke" {
  statement_id             = "public-url-invoke"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.fn["webhook"].function_name
  principal                = "*"
  invoked_via_function_url = true
}

output "webhook_url" { value = aws_lambda_function_url.webhook.function_url }

# Payment pages and the admin page live on the same address; the code reads it from here (an env var would be a cycle).
resource "aws_ssm_parameter" "public_url" {
  name  = "/${local.name}/public_url"
  type  = "String"
  value = trimsuffix(aws_lambda_function_url.webhook.function_url, "/")
}

# ---- the clock ---------------------------------------------------------------

resource "aws_iam_role" "scheduler" {
  name = "${local.name}-scheduler"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "scheduler.amazonaws.com" }
  }] })
}

resource "aws_iam_role_policy" "scheduler" {
  role = aws_iam_role.scheduler.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect = "Allow", Action = "lambda:InvokeFunction", Resource = aws_lambda_function.fn["clock"].arn
  }] })
}

resource "aws_scheduler_schedule" "clock" {
  name                = "${local.name}-clock"
  schedule_expression = "rate(1 minute)"
  flexible_time_window { mode = "OFF" }
  target {
    arn      = aws_lambda_function.fn["clock"].arn
    role_arn = aws_iam_role.scheduler.arn
    retry_policy { maximum_retry_attempts = 0 } # the next tick is a minute away
  }
}
