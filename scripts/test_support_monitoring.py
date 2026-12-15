"""Configuration references omitted by Terraform's verbose test-plan JSON."""


def attach_configuration(plan):
    channel = "google_monitoring_notification_channel.packs"
    uptime = "google_monitoring_uptime_check_config.packs"
    plan["configuration"] = {"root_module": {"resources": [{
        "address": "google_monitoring_alert_policy.packs",
        "expressions": {
            "notification_channels": {"references": [channel + ".name", channel]},
            "conditions": [{"condition_threshold": [{"filter": {"references": [uptime + ".uptime_check_id", uptime]}}]}, {}],
        },
    }]}}
