#!/usr/bin/env bash
# Deploy the stack to AWS (infra/terraform/), run a short simulation there,
# screenshot the dashboard, and tear it all down again.
# Design and results: design-notes/aws-deploy.md.
#
#   scripts/aws_demo.sh preflight         # tools, credentials, $20 budget, commit pushed
#   scripts/aws_demo.sh plan              # terraform plan -out=tfplan, printed in full: READ IT
#   scripts/aws_demo.sh apply             # applies exactly that saved plan, nothing else
#   scripts/aws_demo.sh check-state       # the passwords are in SSM and NOT in terraform.tfstate
#   scripts/aws_demo.sh wait              # instance registered with SSM, bootstrap finished
#   scripts/aws_demo.sh up                # build and start the stack on the instance
#   scripts/aws_demo.sh simulate          # simulate-and-check there (SIM_SECONDS, SIM_RATE)
#   scripts/aws_demo.sh screenshot [PNG]  # tunnel Grafana to localhost:3000 and capture it
#   scripts/aws_demo.sh tunnel            # just the tunnel (Ctrl-C to stop)
#   scripts/aws_demo.sh run 'CMD'         # one bash command on the instance, in /opt/card-authz
#   scripts/aws_demo.sh destroy           # terraform destroy, then verify-destroyed
#   scripts/aws_demo.sh verify-destroyed  # exit 1 if anything of ours is still in the account
#
# Needs terraform, the AWS CLI v2 and its Session Manager plugin, and AWS
# credentials in the environment (a profile or AWS_* variables). Nothing here
# opens a port: commands run through SSM Run Command, Grafana through an SSM
# port-forwarding session.
#
# AWS_REGION (default us-east-1) must match the Terraform region variable.
# NAME (default card-authz) must match its name variable.

set -euo pipefail

cd "$(dirname "$0")/.."
ROOT=$(pwd)
TF_DIR="$ROOT/infra/terraform"
REGION="${AWS_REGION:-us-east-1}"
NAME="${NAME:-card-authz}"
export AWS_REGION="$REGION" AWS_PAGER=""
MAX_BUDGET_USD=20

die() { echo "error: $*" >&2; exit 1; }
tf() { terraform -chdir="$TF_DIR" "$@"; }
tf_out() { tf output -raw "$1"; }

# --- remote: run a bash script on the instance through SSM Run Command ------
# Prints its output and returns its exit code. Run Command keeps only the
# last 24,000 characters of output, so scripts print tails, not whole logs.
remote() {
    local script="$1" timeout="${2:-1800}" instance params command_id status
    instance=$(tf_out instance_id)
    # AWS-RunShellScript runs its commands with sh, which is dash on Ubuntu:
    # no pipefail, no [[ ]]. So the script travels base64-encoded (no quoting
    # to get wrong either) and runs under bash. The cd is conditional: the
    # checkout doesn't exist until the bootstrap has cloned it.
    params=$(python3 -c '
import base64, json, sys
script = "set -euo pipefail\nif [ -d /opt/card-authz ]; then cd /opt/card-authz; fi\n" + sys.argv[1]
encoded = base64.b64encode(script.encode()).decode()
# The script is the argument of bash -c, not its stdin, and stdin is /dev/null: fed
# through a pipe, the first command that reads stdin (docker compose run
# without -T) swallowed the rest of the script, and bash exited 0 having
# skipped it. That is how the first simulate run lost its summary.
print(json.dumps({"commands": [f"bash -c \"$(echo {encoded} | base64 -d)\" < /dev/null"], "executionTimeout": [sys.argv[2]]}))
' "$script" "$timeout")
    command_id=$(aws ssm send-command --instance-ids "$instance" \
        --document-name AWS-RunShellScript --comment "aws_demo.sh" \
        --timeout-seconds 60 --parameters "$params" \
        --query Command.CommandId --output text)
    # Right after send-command the invocation may not exist yet (an error), so
    # an error counts as Pending, but only until the command's own timeout
    # (plus 2 minutes) has passed: never poll forever.
    local deadline=$((SECONDS + timeout + 120))
    while :; do
        sleep 5
        status=$(aws ssm get-command-invocation --command-id "$command_id" \
            --instance-id "$instance" --query Status --output text 2>/dev/null || echo Pending)
        case "$status" in Pending|InProgress|Delayed) ;; *) break ;; esac
        (( SECONDS < deadline )) || { echo "remote command $command_id: no result after ${timeout}s" >&2; return 1; }
    done
    aws ssm get-command-invocation --command-id "$command_id" --instance-id "$instance" \
        --query '[StandardOutputContent, StandardErrorContent]' --output text
    [[ "$status" == Success ]] || { echo "remote command: $status" >&2; return 1; }
}

cmd_preflight() {
    local tool sha account
    for tool in terraform aws session-manager-plugin python3 git; do
        command -v "$tool" >/dev/null || die "$tool is not installed"
    done
    terraform version | head -1
    aws --version
    account=$(aws sts get-caller-identity --query Account --output text) \
        || die "no AWS credentials (set a profile or AWS_* variables)"
    echo "account: $account, region: $REGION"

    # The $20 budget is set by hand in the console (design-notes/aws-deploy.md);
    # refuse to create anything billable until one exists with an alert on it.
    # Budgets is a global service; its API lives in us-east-1.
    local budgets ok=0 b
    budgets=$(aws budgets describe-budgets --region us-east-1 --account-id "$account" \
        --query "Budgets[?BudgetType=='COST' && BudgetLimit.Unit=='USD'].[BudgetName, BudgetLimit.Amount]" \
        --output text 2>/dev/null) || die "can't read AWS Budgets (needs budgets:ViewBudget)"
    while IFS=$'\t' read -r b amount; do
        # No budgets at all comes back as the single word None.
        [[ -z "$b" || "$b" == None || -z "${amount:-}" ]] && continue
        if python3 -c "import sys; sys.exit(0 if float(sys.argv[1]) <= $MAX_BUDGET_USD else 1)" "$amount" \
            && [[ $(aws budgets describe-notifications-for-budget --region us-east-1 \
                --account-id "$account" --budget-name "$b" \
                --query 'length(Notifications)' --output text) -gt 0 ]]; then
            echo "budget: '$b' at \$$amount, with an alert"
            ok=1
        fi
    done <<<"$budgets"
    [[ $ok -eq 1 ]] || die "no cost budget of at most \$$MAX_BUDGET_USD with an alert; create it first"

    # The instance clones this commit from GitHub, so it must be pushed.
    sha=$(git rev-parse HEAD)
    [[ -z "$(git status --porcelain)" ]] || echo "warning: uncommitted changes are NOT deployed"
    git fetch -q origin
    [[ -n "$(git branch -r --contains "$sha")" ]] || die "commit $sha is not pushed to origin"
    echo "commit: $sha (pushed)"

    tf init -input=false >/dev/null
    tf fmt -check -recursive
    tf validate
}

cmd_plan() {
    local sha
    sha=$(git rev-parse HEAD)
    tf init -input=false >/dev/null
    tf plan -input=false -var "region=$REGION" -var "name=$NAME" -var "git_ref=$sha" -out=tfplan
    echo
    echo "Saved to $TF_DIR/tfplan. Read every resource above; 'apply' applies exactly this."
}

cmd_apply() {
    [[ -f "$TF_DIR/tfplan" ]] || die "no saved plan; run 'plan' and read it first"
    local started=$SECONDS
    # A saved plan applies without a prompt, and only what it shows.
    tf apply -input=false tfplan
    rm -f "$TF_DIR/tfplan"
    echo "applied in $((SECONDS - started)) s"
}

cmd_check_state() {
    # Write-only arguments promise the passwords never reach the state. Check
    # it for real: read each one from SSM and search the state file for it.
    # The values are only compared, never printed.
    local state="$TF_DIR/terraform.tfstate" param value
    [[ -f "$state" ]] || die "no state at $state"
    for param in postgres_password grafana_admin_password; do
        value=$(aws ssm get-parameter --name "/$NAME/$param" --with-decryption \
            --query Parameter.Value --output text)
        [[ ${#value} -ge 20 ]] || die "/$NAME/$param looks wrong (${#value} characters)"
        if grep -qF -- "$value" "$state"; then
            die "/$NAME/$param IS in terraform.tfstate"
        fi
        echo "/$NAME/$param: in SSM (${#value} characters), not in the state"
    done
}

cmd_wait() {
    local instance started=$SECONDS state
    instance=$(tf_out instance_id)
    echo "waiting for $instance to register with SSM..."
    until [[ $(aws ssm describe-instance-information \
        --filters "Key=InstanceIds,Values=$instance" \
        --query 'InstanceInformationList[0].PingStatus' --output text 2>/dev/null) == Online ]]; do
        (( SECONDS - started < 600 )) || die "not registered with SSM after 10 minutes"
        sleep 10
    done
    echo "registered after $((SECONDS - started)) s; waiting for the bootstrap..."
    while :; do
        state=$(remote 'if [ -f /var/lib/card-authz-bootstrap.failed ]; then echo FAILED; tail -40 /var/log/card-authz-bootstrap.log;
            elif [ -f /var/lib/card-authz-bootstrap.done ]; then echo DONE; else echo RUNNING; fi' 60)
        case "$state" in
            DONE*) break ;;
            FAILED*) echo "$state"; die "bootstrap failed (log above)" ;;
        esac
        (( SECONDS - started < 1500 )) || die "bootstrap not done after 25 minutes"
        sleep 15
    done
    echo "bootstrap done ($((SECONDS - started)) s of waiting)"
}

cmd_up() {
    # Docker Hub limits anonymous pulls per IP, and an EC2 address is shared
    # with whoever had it before: retry the pull before calling it broken.
    remote '
        git log -1 --oneline
        for i in 1 2 3; do docker compose pull --ignore-buildable -q && break; echo "pull failed, retrying"; sleep 20; done
        started=$SECONDS
        docker compose up -d --build --wait --wait-timeout 600 2>&1 | tail -30
        echo "stack up in $((SECONDS - started)) s"
        docker compose ps --format "table {{.Service}}\t{{.Status}}"
        free -m | head -2
    ' 2400
}

cmd_simulate() {
    # 2 vCPUs: the stack sheds load around 15 swipes/s here
    # (design-notes/load-testing.md), so 10/s for 3 minutes. The velocity limits
    # are raised as for any long simulation (design-notes/velocity-limits.md),
    # so swipes reach captures, reversals and the ledger.
    local seconds="${SIM_SECONDS:-180}" rate="${SIM_RATE:-10}"
    remote "
        export SIM_SECONDS=$seconds SIM_RATE=$rate SIM_RUN_NAME=aws SIM_MIGRATIONS_BASE=origin/main
        export VELOCITY_MAX_AUTHORIZATIONS=1000 VELOCITY_DAILY_LIMIT_CENTS=100000000
        set +e
        docker compose run --rm --build simulate > /var/log/card-authz-simulate.log 2>&1
        status=\$?
        set -e
        tail -60 /var/log/card-authz-simulate.log
        echo '--- simulate.out'
        cat simulator-runs/aws/simulate.out 2>/dev/null | tail -40
        echo '--- timings'
        cat simulator-runs/aws/timings.txt 2>/dev/null
        echo \"exit status: \$status\"
        exit \$status
    " $((seconds + 1800))
}

# The tunnel's local port. Not 3000: the local Compose stack's Grafana
# usually has that, and a screenshot would quietly capture it instead.
LOCAL_PORT="${LOCAL_PORT:-13000}"

start_tunnel() {
    local instance
    instance=$(tf_out instance_id)
    aws ssm start-session --target "$instance" \
        --document-name AWS-StartPortForwardingSession \
        --parameters "{\"portNumber\":[\"3000\"],\"localPortNumber\":[\"$LOCAL_PORT\"]}"
}

cmd_tunnel() {
    echo "Grafana on http://localhost:$LOCAL_PORT (Ctrl-C to stop)"
    start_tunnel
}

# The official Playwright image, pinned: Chromium with every library it
# needs, so the screenshot works on a host without them (this one lacked
# libatk and friends for Playwright's own downloaded browsers).
PLAYWRIGHT_IMAGE="mcr.microsoft.com/playwright:v1.66.0-noble"

cmd_screenshot() {
    local out="${1:-docs/images/dashboard-aws.png}" pid base="http://localhost:$LOCAL_PORT"
    command -v docker >/dev/null || die "docker is needed for the screenshot"
    if curl -sf -o /dev/null --max-time 3 "$base/api/health"; then
        die "something already listens on $LOCAL_PORT; set LOCAL_PORT to a free port"
    fi
    # setsid: the tunnel gets its own process group, so the cleanup below
    # stops the Session Manager plugin too, not just the aws process.
    setsid bash -c "$(declare -f start_tunnel tf_out tf); TF_DIR='$TF_DIR' LOCAL_PORT='$LOCAL_PORT' start_tunnel" \
        >/tmp/aws-demo-tunnel.log 2>&1 &
    pid=$!
    trap 'kill -- -$pid 2>/dev/null || true' RETURN
    for _ in $(seq 60); do
        curl -sf -o /dev/null --max-time 3 "$base/api/health" && break
        sleep 1
    done
    curl -sf -o /dev/null --max-time 3 "$base/api/health" \
        || die "tunnel didn't come up: $(cat /tmp/aws-demo-tunnel.log)"
    mkdir -p "$(dirname "$out")"
    # --network host: the container reaches the tunnel on the host's
    # localhost. Kiosk mode hides Grafana's menus; refresh= turns off the
    # 5 s auto-refresh so the page settles. The anonymous viewer needs no login.
    docker run --rm --network host --ipc=host --user "$(id -u):$(id -g)" \
        -e HOME=/tmp -e OUT="/out/$(basename "$out")" \
        -e URL="$base/d/authz-overview?orgId=1&kiosk=1&from=now-30m&to=now&refresh=" \
        -v "$ROOT/scripts/aws_screenshot.js:/work/shot.js:ro" \
        -v "$(cd "$(dirname "$out")" && pwd):/out" \
        "$PLAYWRIGHT_IMAGE" bash -c \
        'cd /tmp && npm install --silent --no-audit --no-fund playwright@1.66.0 >/dev/null && cp /work/shot.js . && node shot.js'
    [[ -s "$out" ]] || die "no screenshot written"
    echo "saved $out"
}

cmd_destroy() {
    local sha started=$SECONDS
    sha=$(tf_out git_ref 2>/dev/null || git rev-parse HEAD)
    if [[ "${1:-}" != "--yes" ]]; then
        read -r -p "Destroy everything in the $NAME deployment? Type 'destroy': " answer
        [[ "$answer" == destroy ]] || die "not confirmed"
    fi
    tf destroy -input=false -auto-approve -var "region=$REGION" -var "name=$NAME" -var "git_ref=$sha"
    echo "destroyed in $((SECONDS - started)) s"
    cmd_verify_destroyed
}

# Exit 0 if the resource behind ARN still exists (and costs or matters),
# 1 if its own API says it's gone. Terminated instances stay listed for about
# an hour but cost nothing, so they count as gone.
still_exists() {
    local arn="$1" id="${1##*/}" state
    case "$arn" in
        *:instance/*)
            state=$(aws ec2 describe-instances --instance-ids "$id" \
                --query 'Reservations[0].Instances[0].State.Name' --output text 2>/dev/null) || return 1
            [[ "$state" != terminated && "$state" != None ]] ;;
        *:volume/*) aws ec2 describe-volumes --volume-ids "$id" >/dev/null 2>&1 ;;
        *:security-group-rule/*) aws ec2 describe-security-group-rules --security-group-rule-ids "$id" >/dev/null 2>&1 ;;
        *:security-group/*) aws ec2 describe-security-groups --group-ids "$id" >/dev/null 2>&1 ;;
        *:network-interface/*) aws ec2 describe-network-interfaces --network-interface-ids "$id" >/dev/null 2>&1 ;;
        *) return 0 ;;  # can't confirm this type: assume it's still there
    esac
}

cmd_verify_destroyed() {
    # Terraform's word isn't the proof: ask AWS. The tag search finds anything
    # tagged Project=card-authz (default_tags); the explicit checks cover
    # what a tag search can miss or lag on.
    local left=0 out
    check() {  # check DESCRIPTION OUTPUT: anything but empty/None is a leftover
        if [[ -n "$2" && "$2" != None ]]; then
            echo "LEFT: $1: $2"; left=1
        else
            echo "gone: $1"
        fi
    }
    # The tag search is eventually consistent: right after a destroy it still
    # listed the instance, its volume and both security group rules (found on
    # the first real run). So each hit is only a lead, confirmed with its own
    # service; a type we can't confirm counts as left.
    local arn live=""
    for arn in $(aws resourcegroupstaggingapi get-resources --tag-filters "Key=Project,Values=$NAME" \
        --query 'ResourceTagMappingList[].ResourceARN' --output text); do
        if still_exists "$arn"; then live+="$arn "; else echo "stale tag-search hit (gone): $arn"; fi
    done
    check "resources tagged Project=$NAME" "${live% }"
    out=$(aws ec2 describe-instances --filters "Name=tag:Project,Values=$NAME" \
        "Name=instance-state-name,Values=pending,running,stopping,stopped,shutting-down" \
        --query 'Reservations[].Instances[].InstanceId' --output text)
    check "EC2 instances" "$out"
    out=$(aws ec2 describe-volumes --filters "Name=tag:Project,Values=$NAME" \
        --query 'Volumes[].VolumeId' --output text)
    check "EBS volumes" "$out"
    out=$(aws rds describe-db-instances --query "DBInstances[?DBInstanceIdentifier=='$NAME-db'].DBInstanceStatus" --output text)
    check "RDS instance $NAME-db" "$out"
    out=$(aws rds describe-db-snapshots --db-instance-identifier "$NAME-db" \
        --query 'DBSnapshots[].DBSnapshotIdentifier' --output text 2>/dev/null || true)
    check "RDS snapshots" "$out"
    out=$(aws rds describe-db-instance-automated-backups --db-instance-identifier "$NAME-db" \
        --query 'DBInstanceAutomatedBackups[].Status' --output text 2>/dev/null || true)
    check "RDS automated backups" "$out"
    out=$(aws rds describe-db-subnet-groups --query "DBSubnetGroups[?DBSubnetGroupName=='$NAME-db'].DBSubnetGroupName" --output text)
    check "DB subnet group" "$out"
    out=$(aws ec2 describe-security-groups --filters "Name=group-name,Values=$NAME-ec2,$NAME-rds" \
        --query 'SecurityGroups[].GroupId' --output text)
    check "security groups" "$out"
    out=$(aws ssm get-parameters-by-path --path "/$NAME" --recursive --query 'Parameters[].Name' --output text)
    check "SSM parameters under /$NAME" "$out"
    out=$(aws iam get-role --role-name "$NAME-ec2" --query Role.RoleName --output text 2>/dev/null || true)
    check "IAM role $NAME-ec2" "$out"
    out=$(aws iam get-instance-profile --instance-profile-name "$NAME-ec2" \
        --query InstanceProfile.InstanceProfileName --output text 2>/dev/null || true)
    check "instance profile $NAME-ec2" "$out"
    out=$(aws logs describe-log-groups --log-group-name-prefix "/aws/rds/instance/$NAME-db" \
        --query 'logGroups[].logGroupName' --output text)
    check "RDS log groups" "$out"
    [[ $left -eq 0 ]] || die "something is still there (above)"
    echo "nothing left in $REGION"
}

case "${1:-}" in
    preflight) cmd_preflight ;;
    plan) cmd_plan ;;
    apply) cmd_apply ;;
    check-state) cmd_check_state ;;
    wait) cmd_wait ;;
    up) cmd_up ;;
    simulate) cmd_simulate ;;
    tunnel) cmd_tunnel ;;
    run) [[ -n "${2:-}" ]] || die "usage: run 'COMMAND'"; remote "$2" "${3:-600}" ;;
    screenshot) shift; cmd_screenshot "$@" ;;
    destroy) shift; cmd_destroy "$@" ;;
    verify-destroyed) cmd_verify_destroyed ;;
    -h|--help|"") sed -n '2,/^$/p' "$0" | sed 's/^# \{0,1\}//' ;;
    *) die "unknown command: $1 (--help)" ;;
esac
