# Security

Please report vulnerabilities privately through GitHub (**Security → Report a vulnerability**) rather than
in a public issue. You should get an answer within a week.

The pipeline handles credentials for ArcGIS Online and an SMTP server. They are read from `.env` and
environment variables only; never put them in the settings file, in issues or in logs you share.
