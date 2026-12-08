# Security policy

## Supported versions

Only the latest release receives security fixes.

## Reporting a vulnerability

Please do not report vulnerabilities in public issues. Use
[GitHub private vulnerability reporting](https://github.com/stieber-net/image-preparation-mcp/security/advisories/new)
or write to [security@stieber-net.de](mailto:security@stieber-net.de).

Include the affected version, your operating system and MCP client, steps to
reproduce and, if possible, a minimal test file. You can expect a first
response within 14 days. Please give us a reasonable time to release a fix
before disclosing the issue publicly.

## Threat model

The server runs locally with the permissions of the user who starts it. It is
controlled by an AI agent, which may be influenced by untrusted content such
as web pages, documents or the images themselves (prompt injection).

In scope:

- Writing, replacing or deleting files outside the directories allowed with
  `--allow`, including through symbolic links, path traversal or crafted
  sidecars.
- Overwriting files that the server did not create, or modifying source
  images.
- Crashes, excessive memory use or hangs caused by crafted images
  (decompression bombs, malformed RAW files) beyond the documented limits.
- Embedded metadata such as GPS coordinates appearing in output images.
- Server output that leads an agent to treat image or sidecar content as
  instructions.

Out of scope:

- Reading files: the server reads any image path passed by the agent, by
  design. Restrict the agent or client if this is a concern.
- Actions an agent performs with other tools, such as publishing a sidecar or
  an original copy.
- Vulnerabilities in Pillow, LibRaw or other dependencies that do not need a
  change in this project; please report those upstream.
- Incorrect license or attribution data entered by a user or agent.
