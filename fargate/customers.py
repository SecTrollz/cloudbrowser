"""The customer site on AWS Fargate, as one CloudFormation stack.

    python fargate/customers.py <image tag> <address> <price_id:hours,...> [on|off]

It has its own network and its own cluster, apart from the owner's private
cloud browser and everything else in the account:

    site task    dashboard, launcher, gateway and tunnel. Always on. Nothing
                 can connect to it. It connects out to Cloudflare.
    guest tasks  one for each open browser. Only the site task can connect to
                 them, they can only reach the web, and they have no AWS rights.

Passwords and keys are read from Parameter Store, under /cloud-browser-customers/.
A key that isn't set up yet holds the word "unset".
"""

import json
import sys

NAME = "cloud-browser-customers"
REGION = "us-east-2"
BROWSERS = ("chrome", "firefox", "brave", "edge", "chromium", "vivaldi", "tor-browser")
WEB_PORTS = (80, 443, 8080, 8443, 9001)  # 9001 is Tor's. No email ports, so nobody can send spam.
DASHBOARD_KEYS = ("TOAST_SECRET", "TOAST_LAUNCHER_TOKEN", "TOAST_OWNER_EMAIL", "TOAST_PASSWORD_HASH", "TOAST_STRIPE_KEY",
                  "TOAST_STRIPE_WEBHOOK_SECRET", "TOAST_SMTP_HOST", "TOAST_SMTP_USER", "TOAST_SMTP_PASSWORD",
                  "TOAST_MAIL_FROM", "TWILIO_SID", "TWILIO_TOKEN", "TWILIO_FROM")
CLOUDFLARED = "cloudflare/cloudflared:2026.12.2@sha256:1984c699f48667554b8249e4f4953bf3d217ec20a9f6974a3770fb79712087e4"
NO_RIGHTS = {"Capabilities": {"Drop": ["ALL"]}}


def ref(x):
    return {"Ref": x}


def att(x, a):
    return {"Fn::GetAtt": [x, a]}


def sub(x):
    return {"Fn::Sub": x}


def env(**kw):
    return [{"Name": k, "Value": v} for k, v in kw.items()]


def template(image_tag, address, prices, on):
    r = {}

    def add(name, kind, _keep=False, _after=None, **props):
        r[name] = {"Type": "AWS::" + kind, "Properties": props}
        if _keep:
            r[name].update(DeletionPolicy="Retain", UpdateReplacePolicy="Retain")
        if _after:
            r[name]["DependsOn"] = _after

    tags = [{"Key": "Name", "Value": NAME}]
    # ---- Network ----
    add("Vpc", "EC2::VPC", CidrBlock="10.90.0.0/16", EnableDnsSupport=True, EnableDnsHostnames=True, Tags=tags)
    add("Internet", "EC2::InternetGateway", Tags=tags)
    add("Attach", "EC2::VPCGatewayAttachment", VpcId=ref("Vpc"), InternetGatewayId=ref("Internet"))
    add("Routes", "EC2::RouteTable", VpcId=ref("Vpc"), Tags=tags)
    add("Out", "EC2::Route", _after="Attach", RouteTableId=ref("Routes"), DestinationCidrBlock="0.0.0.0/0", GatewayId=ref("Internet"))
    for i, az in enumerate("ab"):
        add(f"Subnet{i}", "EC2::Subnet", VpcId=ref("Vpc"), CidrBlock=f"10.90.{i}.0/24", AvailabilityZone=REGION + az, Tags=tags)
        add(f"Route{i}", "EC2::SubnetRouteTableAssociation", SubnetId=ref(f"Subnet{i}"), RouteTableId=ref("Routes"))
    add("SiteGroup", "EC2::SecurityGroup", VpcId=ref("Vpc"), GroupDescription="Customer site. Nothing can connect to it.",
        SecurityGroupEgress=[{"IpProtocol": "-1", "CidrIp": "0.0.0.0/0"}])
    add("GuestGroup", "EC2::SecurityGroup", VpcId=ref("Vpc"), GroupDescription="Customer browsers. Only the site can connect.",
        SecurityGroupIngress=[{"IpProtocol": "tcp", "FromPort": 6901, "ToPort": 6901, "SourceSecurityGroupId": ref("SiteGroup")}],
        SecurityGroupEgress=[{"IpProtocol": "tcp", "FromPort": p, "ToPort": p, "CidrIp": "0.0.0.0/0"} for p in WEB_PORTS]
        + [{"IpProtocol": "udp", "FromPort": 443, "ToPort": 443, "CidrIp": "0.0.0.0/0"}])
    add("StorageGroup", "EC2::SecurityGroup", VpcId=ref("Vpc"), GroupDescription="Accounts database. Only the site can connect.",
        SecurityGroupIngress=[{"IpProtocol": "tcp", "FromPort": 2049, "ToPort": 2049, "SourceSecurityGroupId": ref("SiteGroup")}])

    # ---- Accounts, time and payments. Encrypted, backed up daily, and kept if the stack is deleted ----
    add("Storage", "EFS::FileSystem", _keep=True, Encrypted=True, BackupPolicy={"Status": "ENABLED"}, FileSystemTags=tags)
    for i in range(2):
        add(f"Mount{i}", "EFS::MountTarget", FileSystemId=ref("Storage"), SubnetId=ref(f"Subnet{i}"), SecurityGroups=[ref("StorageGroup")])
    add("Folder", "EFS::AccessPoint", FileSystemId=ref("Storage"), PosixUser={"Uid": "65534", "Gid": "65534"},
        RootDirectory={"Path": "/accounts", "CreationInfo": {"OwnerUid": "65534", "OwnerGid": "65534", "Permissions": "0700"}})

    # ---- Rights ----
    trust = {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Principal": {"Service": "ecs-tasks.amazonaws.com"}, "Action": "sts:AssumeRole",
        "Condition": {"StringEquals": {"aws:SourceAccount": ref("AWS::AccountId")}}}]}

    def role(name, *statements):
        add(name, "IAM::Role", AssumeRolePolicyDocument=trust, Policies=[{"PolicyName": "only", "PolicyDocument": {
            "Version": "2012-10-17", "Statement": [{"Effect": "Allow", **s} for s in statements]}}])
    cluster = {"ArnEquals": {"ecs:cluster": att("Cluster", "Arn")}}
    here = "arn:aws:ecs:" + REGION + ":${AWS::AccountId}:"
    role("StartRole",  # what AWS itself uses to start the site
         {"Action": "ecr:GetAuthorizationToken", "Resource": "*"},
         {"Action": ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"],
          "Resource": sub("arn:aws:ecr:" + REGION + ":${AWS::AccountId}:repository/cloud-browser/*")},
         {"Action": ["logs:CreateLogStream", "logs:PutLogEvents"], "Resource": att("Logs", "Arn")},
         {"Action": "ssm:GetParameters", "Resource": sub("arn:aws:ssm:" + REGION + ":${AWS::AccountId}:parameter/" + NAME + "/*")})
    role("SiteRole",  # what the site can do: start, see and stop customers' browsers. It can't pass on any role.
         {"Action": "ecs:RunTask", "Resource": sub(here + "task-definition/cloud-browser-guest-*:*"), "Condition": cluster},
         {"Action": ["ecs:StopTask", "ecs:DescribeTasks"], "Resource": sub(here + "task/" + NAME + "/*")},
         {"Action": "ecs:ListTasks", "Resource": "*", "Condition": cluster})

    # ---- Tasks ----
    add("Cluster", "ECS::Cluster", ClusterName=NAME)
    add("Logs", "Logs::LogGroup", LogGroupName="/" + NAME, RetentionInDays=30)
    common = {"RequiresCompatibilities": ["FARGATE"], "NetworkMode": "awsvpc"}
    for b in BROWSERS:
        # No role and no logs: a browser can't touch AWS, and what customers do isn't recorded.
        add("Guest" + b.replace("-", "").capitalize(), "ECS::TaskDefinition", Family="cloud-browser-guest-" + b, Cpu="2048", Memory="4096",
            ContainerDefinitions=[{
                "Name": "browser", "Image": f"kasmweb/{b}:1.18.0-rolling-weekly", "Essential": True, "StopTimeout": 5,
                "Environment": env(KASM_SVC_AUDIO="0"), "PortMappings": [{"ContainerPort": 6901}],
                "LinuxParameters": {**NO_RIGHTS, "Tmpfs": [{"ContainerPath": "/dev/shm", "Size": 512, "MountOptions": ["mode=1777", "nosuid", "nodev"]}]},
            }], **common)

    def secret(k):
        return {"Name": k, "ValueFrom": f"/{NAME}/{k}"}

    def part(name, image, **kw):
        return {"Name": name, "Image": image, "Essential": True, "LinuxParameters": NO_RIGHTS, "LogConfiguration": {
            "LogDriver": "awslogs", "Options": {"awslogs-group": ref("Logs"), "awslogs-region": REGION, "awslogs-stream-prefix": name}}, **kw}
    ours = "${AWS::AccountId}.dkr.ecr." + REGION + ".amazonaws.com/cloud-browser/"
    tmp = {**NO_RIGHTS, "Tmpfs": [{"ContainerPath": "/tmp", "Size": 64}]}
    add("Site", "ECS::TaskDefinition", Family=NAME, Cpu="512", Memory="2048", ExecutionRoleArn=att("StartRole", "Arn"),
        TaskRoleArn=att("SiteRole", "Arn"), Volumes=[{"Name": "accounts", "EFSVolumeConfiguration": {
            "FilesystemId": ref("Storage"), "TransitEncryption": "ENABLED", "AuthorizationConfig": {"AccessPointId": ref("Folder")}}}],
        ContainerDefinitions=[
            part("dashboard", sub(ours + "dashboard:" + image_tag), ReadonlyRootFilesystem=True, LinuxParameters=tmp,
                 Environment=env(TOAST_BACKEND="fargate", TOAST_LISTEN="127.0.0.1:8090", TOAST_LAUNCHER="http://127.0.0.1:8091",
                                 TOAST_TRUSTED_GATEWAY="127.0.0.1", TOAST_DB_JOURNAL="DELETE", TOAST_STRIPE_PRICES=prices,
                                 TOAST_MAX_BROWSERS="4", TOAST_MAX_HOURS="168", TOAST_SMTP_PORT="465"),
                 Secrets=[secret(k) for k in DASHBOARD_KEYS], MountPoints=[{"SourceVolume": "accounts", "ContainerPath": "/data"}]),
            part("launcher", sub(ours + "dashboard:" + image_tag), ReadonlyRootFilesystem=True, LinuxParameters=tmp,
                 Command=["python", "launcher_ecs.py"], Secrets=[secret("TOAST_LAUNCHER_TOKEN")],
                 Environment=env(TOAST_CLUSTER=NAME) + [
                     {"Name": "TOAST_SUBNETS", "Value": {"Fn::Join": [",", [ref("Subnet0"), ref("Subnet1")]]}},
                     {"Name": "TOAST_SECURITY_GROUP", "Value": ref("GuestGroup")}]),
            part("gateway", sub(ours + "gateway:" + image_tag),
                 Environment=env(TOAST_HOSTNAME=address, TOAST_DASHBOARD="127.0.0.1:8090", TOAST_TUNNEL_FROM="127.0.0.1",
                                 MODSEC_RULE_ENGINE="On", BLOCKING_PARANOIA="1", MODSEC_AUDIT_LOG_PARTS="AHZ"),
                 HealthCheck={"Command": ["CMD", "curl", "-sf", "http://127.0.0.1:8080/healthz"], "StartPeriod": 60}),
            part("tunnel", CLOUDFLARED, ReadonlyRootFilesystem=True, Command=["tunnel", "--no-autoupdate", "run"],
                 Secrets=[secret("TUNNEL_TOKEN")], DependsOn=[{"ContainerName": "gateway", "Condition": "HEALTHY"}]),
        ], **common)
    add("Service", "ECS::Service", _after=["Mount0", "Mount1", "Out"], Cluster=ref("Cluster"), ServiceName="site", LaunchType="FARGATE",
        TaskDefinition=ref("Site"), DesiredCount=1 if on else 0,
        # Never two at once: they would share one database.
        DeploymentConfiguration={"MinimumHealthyPercent": 0, "MaximumPercent": 100, "DeploymentCircuitBreaker": {"Enable": True, "Rollback": False}},
        NetworkConfiguration={"AwsvpcConfiguration": {"AssignPublicIp": "ENABLED", "Subnets": [ref("Subnet0"), ref("Subnet1")],
                                                     "SecurityGroups": [ref("SiteGroup")]}})
    return {"AWSTemplateFormatVersion": "2010-09-09", "Description": "ByteSwamp Cloud Browser for customers", "Resources": r}


def deploy(image_tag, address, prices, on):
    import boto3
    cfn = boto3.client("cloudformation", region_name=REGION)
    args = {"StackName": NAME, "TemplateBody": json.dumps(template(image_tag, address, prices, on), separators=(",", ":")),
            "Capabilities": ["CAPABILITY_IAM"]}
    exists = any(s["StackName"] == NAME for s in cfn.describe_stacks()["Stacks"])
    return (cfn.update_stack if exists else cfn.create_stack)(**args)["StackId"]


if __name__ == "__main__":
    if len(sys.argv) not in (4, 5):
        sys.exit(__doc__)
    print(deploy(*sys.argv[1:4], on=sys.argv[4:] != ["off"]))
