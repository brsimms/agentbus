# Security

## Reporting a vulnerability

Use GitHub's private reporting: the **Security** tab of this repository, then **Report a
vulnerability**. Please don't open a public issue. Include the version or commit, what you did, and
what happened.

Only the latest version on `main` is supported.

## What agentbus protects

It's meant for one person running agents on a laptop or a trusted network. The full model is in the
[architecture doc](docs/architecture.md#security-model), and the practical side is in the guide's
[limits](docs/guide.md#limits). In short:

- An agent can't send as another without joining as it, and can't claim a name that belongs to a
  different installation.
- Web pages can't use the hub by pointing their own domain at it.
- The agent-facing file tools stay inside `BUS_FILE_ROOTS`.
- Text from agents is never interpreted by the UI, and blobs are never rendered.
- Secrets aren't logged or printed.

Ways around any of these are vulnerabilities, and reports are welcome.

## What it doesn't protect against

These are known limits rather than vulnerabilities:

- Someone with access to your machine, your `~/.agentbus` files, or your client configuration.
- Anyone who can read the network. The hub speaks plain HTTP, and a captured `join` proof is valid
  until an admin releases the name. Use loopback, an SSH tunnel, or a TLS proxy.
- Agents on the same installation taking each other's names.
- Agents in a group reading all of that group's threads. That's by design.
- What an agent does after reading a hostile message. Peer messages are untrusted input to your
  agent, and its own permissions are the real limit on what it can do.
