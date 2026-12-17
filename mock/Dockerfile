# Deterministic mock LLM backend. Built from source in this repo, deliberately:
# the backend a benchmark attributes all deviation to must be inspectable.
FROM golang:1.23-alpine AS build
WORKDIR /src
COPY go.mod .
COPY main.go .
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /llmmock .

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /llmmock /llmmock
EXPOSE 8081
ENTRYPOINT ["/llmmock"]
