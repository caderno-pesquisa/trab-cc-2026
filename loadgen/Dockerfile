FROM golang:1.23-alpine AS build
WORKDIR /src
COPY go.mod .
COPY main.go .
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /streamload .

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /streamload /streamload
ENTRYPOINT ["/streamload"]
