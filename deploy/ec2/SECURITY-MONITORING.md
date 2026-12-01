# Host security monitoring

The production EC2 server uses ClamAV and passive Suricata network monitoring. The collector runs once per minute, writes a bounded dashboard snapshot, and sends deduplicated alerts through the existing application email service. A successful send means the email provider accepted the message, not proof of inbox delivery. Provider usage charges still apply; the monitoring software has no subscription.

The collector reads service health, scan results and Suricata alerts. It reports stale sensor events and the dashboard flags snapshots older than three minutes. If the whole server or network goes down, this same-host collector cannot send alerts. Independent outage monitoring and a human response process remain necessary. This installation alone does not satisfy every Con Edison requirement.

ClamAV scheduled scans cover /etc, /home, /opt, /tmp and /usr/local; they exclude virtual filesystems, signature storage and Docker overlay layers. Staff devices, the separate database, container image vulnerability assessment, and encrypted network contents require separate controls. Scans report detections without deleting files.

Runtime state lives in /var/lib/home-energy-watch-security/state.json (root-only); a summary without packet payloads or customer records is written to /opt/home-energy-watch/output/.security/monitoring.json. The application shows it only through the admin checklist. Source alert logs remain on the host. Inspect systemd journals for failed collection and mail delivery.

Deployment: install security-monitor.py as /usr/local/lib/home-energy-watch-security/monitor.py and the accompanying service/timer under /etc/systemd/system, then daemon-reload and enable the timer. Configure Suricata on the active network interface and verify its rule loading and harmless test detection before reporting coverage. Keep Suricata rule updates and log rotation enabled. The collector does not change firewall rules, quarantine files, or modify customer data.
