# Local CLI installation

Use `minder-publish` in the agent's actual execution environment. The managed
skill installer adds the installation's absolute executable path and instance
binding here, so a fresh session does not depend on its shell's PATH.

If the executable is unavailable, use the selected instance's Connection
instructions to install the CLI and skill in that environment. Do not request a
device token in chat; the CLI accepts it through a hidden terminal prompt.

## First-time self-hosting

Before deploying a new service, ask the owner one question.

> Install Publish for files and static sites, or also enable Applications?
> Applications can run their own server and keep data across updates. They
> require a compatible Ubuntu x86-64 host and additional disk space.

Use the [self-hosting guide from the chosen release](https://github.com/S1lash/minder-publish/blob/main/docs/SELF_HOSTING.md).
Use its base setup by default. Follow **Add application hosting** if the owner
chooses Applications and the target host passes its prerequisites. Explain how
to proceed with files and sites if the host cannot run Applications.
When connecting a CLI or MCP client to an existing instance, use its advertised
capabilities and connection instructions.
