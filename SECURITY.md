# Security policy

The SDK handles runner tokens and the secrets they unlock, so please report
suspected security problems privately.

## Supported versions

The SDK is before 1.0. Security fixes go into the latest release only.

| Version | Security fixes |
| ------- | -------------- |
| 0.1.x   | Yes            |

## Report a vulnerability

Use GitHub private vulnerability reporting:

1. Open this repository's **Security** tab.
2. Select **Report a vulnerability**.
3. Fill in the private advisory form.

Don't open a public issue, discussion or pull request for an undisclosed
vulnerability. Don't include live tokens, customer data, private server URLs
or secrets from a system you don't own.

Include enough to reproduce and assess the report:

- what the vulnerability is and what it affects
- the SDK version, Python version and platform
- the options and setup it needs
- steps to reproduce or a minimal proof of concept
- logs with every secret removed

Problems in the Dopbase server itself go to the
[server repository](https://github.com/dophq/dopbase/security). The server's
security model is in the
[Dopbase documentation](https://docs.dopbase.com/reference/security).
