# Streaming: watch the answer arrive

## Normal completion

```mermaid
sequenceDiagram
    participant Client as Your app
    participant Gateway as Gateway
    participant Provider as Groq or OpenRouter
    Client->>Gateway: Team key, messages, stream true
    Gateway->>Gateway: Authenticate and check provider permissions
    Gateway->>Provider: Open one stream and request usage
    Provider-->>Gateway: Successful SSE response headers
    Gateway-->>Client: HTTP 200, text/event-stream
    loop Each piece of the answer
        Provider-->>Gateway: Text delta
        Gateway-->>Client: Validated text delta immediately
    end
    Provider-->>Gateway: Finish reason and usage when available
    Gateway-->>Client: Finish reason and normalized usage
    Provider-->>Gateway: DONE
    Gateway-->>Client: DONE
    Gateway->>Gateway: Close upstream and log usage summary
```

SSE means Server-Sent Events: small messages on a single HTTP response.
The gateway forwards text without collecting the whole answer. Provider-specific
reasoning and metadata are omitted. Buffering is bounded to one SSE event (1 MiB
of decoded characters); slow clients naturally slow reading from the provider.

## Where errors go

```mermaid
flowchart TD
    Failure[Something fails] --> Headers{Have stream headers been sent?}
    Headers -- No --> JSON[Normal JSON error with HTTP error status]
    Headers -- Yes --> SSE[HTTP stays 200]
    SSE --> Error[Send a safe error event]
    Error --> End[Send DONE and close connection]
    JSON --> Close[Close upstream]
    End --> Close
    Close --> Same[No retry and no switch to another provider]
```

Clients must inspect events for `error`; HTTP 200 or DONE alone does not mean the
generation succeeded. An upstream EOF without DONE is an `incomplete_stream`.
A normal `finish_reason: length` means the token cap was reached, not a transport
failure. JSON validation errors in the request still return 422.

## If the caller disconnects

```mermaid
sequenceDiagram
    participant Client as Your app
    participant Gateway as Gateway
    participant Provider as Selected provider
    Client->>Gateway: Start request
    Gateway->>Provider: Start generation
    Client--xGateway: Close connection or press Ctrl+C
    Gateway->>Gateway: Cancel pending open or stream read
    Gateway--xProvider: Close upstream HTTP connection
    Gateway->>Gateway: Log disconnected and usage if received
```

Closing the HTTP connection stops gateway work. Whether generation and billing
stop immediately depends on the upstream service. Missing final usage stays
unknown; it is never counted as zero or estimated from partial text.

## Usage accounting today

```mermaid
flowchart LR
    Groq[Groq usage or x_groq.usage] --> Normalize[Top-level usage: input, output, total tokens]
    OpenRouter[OpenRouter final usage chunk] --> Normalize
    Normalize --> Client[Final chunk to caller]
    Normalize --> Log[One JSON summary in gateway logs]
    Missing[Disconnect or absent usage] --> Unknown[usage null in summary]
```

Logs include team, provider, served model, outcome, and token counts. They do not
contain prompts, generated text, or keys. Usage is request-local. Configured
teams now use [durable token budgets](budgets.md): completed streams with validated
usage settle their reservation; incomplete streams and missing usage retain it.
Monetary accounting remains future work.

## Try it locally

Start the gateway in the first PowerShell terminal:

```powershell
.\.venv\Scripts\python.exe -m uvicorn llm_gateway.main:app --reload
```

In a second terminal in the project folder:

```powershell
.\.venv\Scripts\python.exe scripts/stream_chat.py --provider groq
.\.venv\Scripts\python.exe scripts/stream_chat.py --provider openrouter
```

The script reads the demo team key from `.env`, prints text as it arrives, and
reports token usage at the end. Press Ctrl+C to disconnect. Each invocation makes
one real request. Swagger is useful for inspecting the endpoint but may buffer
its response display; use the script to see delivery timing.

Equivalent request body (send your gateway Bearer key in the header):

```json
{
  "provider": "groq",
  "stream": true,
  "messages": [{"role": "user", "content": "Explain streaming in two sentences."}],
  "max_completion_tokens": 512
}
```

Read `choices[].delta.content` from each `data:` JSON event. Usage-only events
may have empty choices. Ignore colon-prefixed heartbeat comments. Stop on
`data: [DONE]`; remember any preceding error event.

## Verification

```mermaid
flowchart LR
    Tests[Automated tests] --> Bytes[Fragmented SSE and Unicode]
    Tests --> Timing[First chunk arrives before next upstream chunk]
    Tests --> Cleanup[Disconnect, cancellation and send failure close upstream]
    Tests --> Errors[Errors before and after headers]
    Tests --> Usage[Final usage normalized or unknown]
    Live[Opt-in live smoke] --> Providers[Groq and OpenRouter]
```

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts/smoke_groq.py --provider groq --stream
.\.venv\Scripts\python.exe scripts/smoke_groq.py --provider openrouter --stream
```

The smoke script checks the real provider through the in-process ASGI endpoint;
its HTTPX transport buffers output. Incremental delivery and disconnect behavior
are verified separately by the ASGI tests and the running-server demo.

Contracts: [Groq chat](https://console.groq.com/docs/api-reference) and
[OpenRouter streaming](https://github.com/OpenRouterTeam/docs/blob/main/api_reference/streaming.mdx).
