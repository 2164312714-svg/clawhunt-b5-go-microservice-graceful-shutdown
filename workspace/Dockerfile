FROM golang:1.22-alpine AS build
WORKDIR /src
COPY go.mod ./
COPY cmd ./cmd
COPY internal ./internal
RUN CGO_ENABLED=0 go build -trimpath -o /ordersvc ./cmd/server

FROM scratch
COPY --from=build /ordersvc /ordersvc
EXPOSE 8080
ENTRYPOINT ["/ordersvc"]
