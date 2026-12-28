// Command server runs the order-processing microservice.
package main

import (
	"log"
	"os"

	"ordersvc/internal/app"
)

func main() {
	cfg := app.ConfigFromEnv()
	if err := app.Run(cfg); err != nil {
		log.Printf("server exited with error: %v", err)
		os.Exit(1)
	}
}
