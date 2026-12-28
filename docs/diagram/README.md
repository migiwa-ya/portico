# Portico architecture diagrams

[日本語](README.ja.md)

## Ports and adapters

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 6, "rankSpacing": 40, "padding": 5, "subGraphTitleMargin": {"top": 0, "bottom": 4}}}}%%
flowchart LR
  callers["<b>Callers</b><br/>AI agents, apps, CI"]
  subgraph sources["Secret source adapters"]
    file
    ownStore["your adapter"]
  end
  subgraph core["Portico core"]
    subgraph inner[" "]
      entry["<b>Entrances</b><br/>HTTP and CLI"]
      daemon["<b>Lane daemon</b>"]
      store(["Secret source port"])
      bridge["<b>Key bridge</b>"]
    end
    worker["<b>Worker</b><br/>one per request"]
    chat(["Chat port"])
    ops(["Operation port"])
  end
  subgraph chatAdapters["Chat adapters"]
    anthropic
    gemini
    openai_compatible
    ownChat["your adapter"]
  end
  services["<b>External services</b>"]
  subgraph opAdapters["Operation adapters"]
    github
    colab
    openai_image
    jev
    ownOp["your adapter"]
  end

  callers --> entry --> daemon --> worker
  file & ownStore --> store --> bridge -->|key| worker
  worker <--> chat
  worker <===>|HTTPS| services
  worker <--> ops
  chat <--> anthropic & gemini & openai_compatible & ownChat
  ops <--> github & colab & openai_image & jev & ownOp

  classDef port fill:#287d4b,stroke:#287d4b,color:#ffffff
  classDef own stroke-dasharray:5 4
  class chat,ops,store port
  class ownChat,ownOp,ownStore own
  style inner fill:none,stroke:none
```

The green ports are the connection points on the boundary of the Portico core. Adapters connect there. One port accepts several adapters. An adapter is the code that absorbs differences in formats or key storage, and adapters do not depend on each other. Dashed boxes are adapters you can add.

| Port | Adapters | What the adapter does |
| --- | --- | --- |
| Chat, Operation | [presets](../../presets/) | Builds the request for each service from the common input, and turns the response into the common result |
| Secret source | [adapters](../../adapters/) | Reads the key from where it is stored |

The core handles all communication with external services. The worker compares the request built by the adapter with the registered destinations, adds the key, sends the request, and checks that the key does not appear in the result.

Seats, destinations and the way keys are attached live in `definition.json`, separate from the adapter. Both the core and the adapter validate these settings. Some adapters fix the destination URL themselves. One adapter can serve several settings: `openai_compatible` serves both OpenAI and OpenCode Go.

You can add any kind of adapter without changing the core. The worker loads chat and operation adapters, and the key bridge loads secret source adapters. The HTTP entrance also uses chat adapters to validate requests.

## How a request flows

```mermaid
sequenceDiagram
  autonumber
  participant C as Caller
  participant E as Entrance<br/>(HTTP or CLI)
  participant D as Lane daemon
  participant W as Worker
  participant A as Adapter
  participant B as Key bridge
  participant S as External service
  C->>E: Request
  Note over E: Choose the lane from<br/>the model or operation
  E->>D: Assignment and input
  D->>B: Register the request
  D->>W: Start one worker
  W->>A: Input
  A-->>W: Request in the service's format
  W->>B: Claim the key
  B-->>W: Key, once only
  W->>S: Send with the key (HTTPS)
  S-->>W: Response
  W->>A: Response
  A-->>W: Result
  Note over W: Check that the result<br/>does not contain the key
  W-->>C: Checked result, through the daemon and the entrance
```

This is the basic flow. Some requests differ:

- An operation that contacts the service several times repeats steps 5, 6 and 9 to 12.
- When the key is exchanged for a short-lived token, that exchange comes before step 9.
- For some kinds of key, the worker also checks the raw response before step 11.
- On Linux, Colab sessions and GitHub job logs use separate optional relays.
- The entrance answers `portico.list` and `portico.help` itself, without starting a worker.

There are two entrances, HTTP and CLI. Typed operations from the CLI go straight to the lane daemon. Chat requests from the CLI go through the HTTP entrance.

The entrance and the worker run under different OS accounts. The daemon and the worker share the account of their lane. See [isolation by lane](../architecture.md#isolation-by-lane) and [running components](../operations.md#running-components).
