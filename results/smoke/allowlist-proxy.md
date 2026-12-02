# Linux allowlist proxy verification

The host now runs a dedicated Squid listener on the bridge gateway for the
`dynbench-egress` Docker bridge. Its ACL permits only `.deepseek.com`,
`.openlux.ai`, `.docker.io`, and `.docker.com`. The host firewall drops other
traffic from the bridge subnet and allows only the proxy port.

Verified with real containers:

- Proxy + `https://api.deepseek.com/models`: source response `401`, proving the
  request reached the allowed origin without exposing a key.
- Proxy + `https://example.com`: Squid `TCP_DENIED/403`.
- Direct socket connections from the dedicated bridge to DeepSeek and
  example.com: timed out at the firewall.
- The Docker runner's `model-api-only` mode now selects `dynbench-egress`, adds
  `host.docker.internal`, injects only the proxy variables, and records the
  network policy in its protocol hash.

Configuration and firewall setup are reproducible with
`scripts/setup_allowlist_proxy.sh`. No credentials are stored in the proxy
configuration or this report.
