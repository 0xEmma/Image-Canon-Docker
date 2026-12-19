# Security

Please do not post `auth.json`, ID tokens, AWS temporary credentials, presigned
URLs, or full request dumps in public issues. Those are credentials.

- Keep `config/auth.json` at mode `600`, out of git, and out of shared backups.
  If it leaks, log in again and replace it.
- Prefer mounting the auth file or using a Docker secret. Environment variables
  can be visible in `docker inspect` and process listings; base64 is not
  encryption.
- If you find a vulnerability, use GitHub private vulnerability reporting if it
  is enabled, or open a private issue. Otherwise send a redacted description
  without live credentials.
- This is an unofficial, unsupported integration with image.canon. Canon can
  change endpoints, auth, or terms at any time.