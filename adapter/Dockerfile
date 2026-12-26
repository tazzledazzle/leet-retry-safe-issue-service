FROM golang:1.27 AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY *.go ./
RUN CGO_ENABLED=0 go build -trimpath -o /adapter .

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /adapter /adapter
EXPOSE 8080 9090
ENTRYPOINT ["/adapter"]
