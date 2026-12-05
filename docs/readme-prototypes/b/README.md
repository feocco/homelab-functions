# homelab-functions

*The part of the homelab that taps you on the shoulder, and listens when you answer.*

Most homelab apps want to do the same few things: tell someone something, ask a question,
record what happened, check on a neighbour. homelab-functions is where those things live
once, so every app does them the same way.

## The idea in one picture

```mermaid
flowchart LR
    subgraph callers["Who asks"]
        A1["Assistants and reviewers"]
        %% covers: rosie, second-eye
        A2["Incident and repair agents"]
        %% covers: homelab-sre-agent
        A3["Household automations"]
        %% covers: household-workflows
        A4["Checkers and monitors"]
        %% covers: runtime-checkers, homelab-monitor, credit-watch, pirate-radio
    end

    subgraph fn["homelab-functions"]
        direction TB
        M["A fixed menu of named actions"]
        L[("Shared ledger: what was said, and what came back")]
        M <--> L
    end

    subgraph world["What it reaches"]
        P["Phones, through Home Assistant"]
        G["GitHub, as a bot"]
        C["The homelab's service catalog"]
    end

    callers -->|"ask by name"| M
    M --> P
    M --> G
    C --> M
    P -->|"a tap or a reply"| L
    L -->|"read the answer"| callers
```

## Three ideas to hold

**1. A menu, not a pipe.** Callers can only order what is on the menu. There is no "forward
anything to Home Assistant". That keeps the credential small and the behavior predictable,
and it is why an action only exists when several callers want the same thing.

**2. The ledger is the conversation.** A notification is not fire-and-forget. What was
sent, and what the person tapped or typed back, are kept together. A caller that sent a
question later reads the answer from the same place. Because the ledger is shared, each
caller keeps to its own labels so replies do not get crossed.

**3. One action, three doors.** A caller can use plain HTTP, a Python client, or an MCP
tool. All three are the same action with the same name. They are generated from one
registry, so they cannot disagree.

## A request, end to end

An agent finds a problem and wants a human's go-ahead:

```mermaid
sequenceDiagram
    participant Agent
    participant Fn as homelab-functions
    participant Phone
    Agent->>Fn: notify (with an approve button)
    Fn->>Phone: push notification
    Fn-->>Agent: sent, with an id
    Phone->>Fn: person taps Approve
    Fn->>Fn: record the tap in the ledger
    Agent->>Fn: list replies for my conversation
    Fn-->>Agent: approved
```

## What it will never be

A general remote control for the house. If a caller needs live state or arbitrary device
control, it connects to Home Assistant itself.

## Read next

| If you want to... | Go to |
| --- | --- |
| See every action with examples | The [live reference](https://homelab-functions.home.feocco.com/docs), generated from the running service |
| Know why it is built this way | [docs/architecture.md](../../architecture.md) |
| Change the code, or you are an agent | [AGENTS.md](AGENTS.md) |
