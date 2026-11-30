# ---- SPA build stage ----
FROM node:22-alpine AS spa
WORKDIR /spa
COPY web/spa/package.json web/spa/package-lock.json ./
RUN npm ci
COPY web/spa/ ./
RUN npm run build   # -> /spa/dist

# ---- Go build stage ----
FROM golang:1.26-alpine AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
# Use the freshly built SPA so the embedded assets are always current.
RUN rm -rf web/spa/dist
COPY --from=spa /spa/dist web/spa/dist
ENV CGO_ENABLED=0 GOOS=linux
RUN go build -ldflags="-s -w" -o /out/server ./cmd/server \
 && go build -ldflags="-s -w" -o /out/worker ./cmd/worker

# ---- runtime stage ----
FROM alpine:3.20
# The Recordings folder is shared with the notetaker container (another user):
# both images create it the same way (group 10010, setgid, group-writable), so
# the named volume gets these permissions whichever container mounts it first.
RUN apk add --no-cache ca-certificates tzdata && adduser -D -u 10001 app \
 && addgroup -g 10010 recordings && addgroup app recordings \
 && mkdir -p /app/recordings && chown app:recordings /app/recordings && chmod 2775 /app/recordings
USER app
WORKDIR /app
COPY --from=build /out/server /app/server
COPY --from=build /out/worker /app/worker
EXPOSE 8080
CMD ["/app/server"]
