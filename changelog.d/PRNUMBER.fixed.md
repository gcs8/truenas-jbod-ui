Made blank Admin text settings and blank `APP_GID` fall back to their defaults
outside Compose while keeping invalid values refused. Stripped whitespace-only
paths in backup recovery and omitted JSON bodies on 204 and 304 error replies.
