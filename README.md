# homelab-functions

A typed-action RPC broker for operations shared across the homelab: mobile
notifications and their replies, feedback, the generated service catalog,
workflow reports, API credit state, spoken catch-up, pull-request reviews
posted under a GitHub App identity, and a Hue house-light signal.

Callers share one contract instead of reimplementing notify, approval, or
catalog access. The broker is not a generic Home Assistant proxy.

## Architecture

![Overview of callers, the typed action registry, the service catalog, the append-only notification ledger, HA notify services, and the GitHub App.](docs/diagrams/overview.png)

The PNG is checked in for clients that do not render Mermaid, including the
GitHub mobile app. The Mermaid source below is the diagram GitHub's web UI
renders.

```mermaid
flowchart LR
    subgraph callers["Callers"]
        direction TB
        A1["Assistants and reviewers"]
        %% covers: rosie, second-eye
        A2["Incident and repair agents"]
        %% covers: homelab-sre-agent
        A3["Household automations"]
        %% covers: household-workflows
        A4["Runtime checkers and monitors"]
        %% covers: runtime-checkers, homelab-monitor, credit-watch, pirate-radio
    end

    subgraph core["homelab-functions"]
        direction TB
        R["Typed action registry"]
        C["Service catalog"]
        L[("Append-only notification ledger")]
        R --> C
        R --> L
    end

    subgraph downstream["Downstream"]
        direction TB
        G["GitHub App"]
        P["HA notify services"]
    end

    callers -->|"REST, Python client, or MCP"| R
    R --> G
    R --> P
    P -->|"notification actions"| L
```

## Mental model

**1. A typed action registry, not a generic proxy.** Callers invoke only the
operations declared in `ACCESS_VECTOR`. There is no pass-through to Home
Assistant entity state, the event bus, or `call_service`, so a bearer token
cannot become a Home Assistant admin credential. An operation is added only
when more than one caller needs the same stable contract.

**2. An append-only notification ledger.** Notifications are not fire-and-forget.
Outbound messages and inbound notification actions or text replies are stored
in one ledger. A caller later reads its own results from that ledger, keyed by
the group, tag, and action prefix it owns. Those labels stay unique per
conversation so records from different callers do not collide.

**3. One operation, three bindings.** Each registry operation is exposed as a
REST endpoint, a `HomelabFunctionsClient` method, and an MCP tool, all named
by the same operation id and generated from the registry so the bindings
cannot disagree.

## Approval flow

When a caller needs a human approval, it sends a notification through the
configured Home Assistant notify service, then polls the ledger with a stable
tag:

![Sequence of notify_joe with approval, a mobile push, a notification action appended to the ledger, and list_notifications returning approved.](docs/diagrams/approval.png)

```mermaid
sequenceDiagram
    participant Agent
    participant Broker as homelab-functions
    participant HA as HA notify service
    Agent->>Broker: notify_joe with approval
    Broker->>HA: mobile push
    Broker-->>Agent: 200, notification id
    HA->>Broker: notification action
    Note over Broker: append to the ledger
    Agent->>Broker: list_notifications by group and tag
    Broker-->>Agent: approved
```

## What it is not

A generic remote-control API for the house. Callers that need entity state,
event subscriptions, or arbitrary service calls use
`homelab.HomeAssistantWebSocketClient` in their own process.

## Next

| If you want | Go to |
| --- | --- |
| API reference, examples, and recipes | The [live docs](https://homelab-functions.home.feocco.com/docs#overview), generated from the running service. That hostname is behind Authentik forward-auth (OIDC). |
| Design rationale and the caller matrix | [docs/architecture.md](docs/architecture.md#callers) |
| Commands, invariants, and how to change the registry | [AGENTS.md](AGENTS.md) |
