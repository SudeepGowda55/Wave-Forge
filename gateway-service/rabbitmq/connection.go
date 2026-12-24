package rabbitmq

import (
	"log"
	"os"
	"sync"

	amqp "github.com/rabbitmq/amqp091-go"
)

var (
	mu      sync.Mutex
	conn    *amqp.Connection
	channel *amqp.Channel
)

func ConnectToRabbitMQ() {
	if err := connect(); err != nil {
		log.Fatalln(err.Error())
	}
}

func connect() error {
	if conn != nil {
		_ = conn.Close()
	}

	var err error

	if conn, err = amqp.Dial(os.Getenv("RABBITMQ_URL")); err != nil {
		return err
	}

	if channel, err = conn.Channel(); err != nil {
		return err
	}

	_, err = channel.QueueDeclare(
		"file_uploaded",
		true, // durable: RabbitMQ 4.4.2+ refuses non-durable shared queues
		false,
		false,
		false,
		nil,
	)

	return err
}

// PublishFileUploaded queues an upload for the converter, reconnecting first if the broker dropped the connection.
func PublishFileUploaded(body []byte) error {
	mu.Lock()
	defer mu.Unlock()

	if channel == nil || channel.IsClosed() {
		if err := connect(); err != nil {
			return err
		}
	}

	return channel.Publish(
		"",
		"file_uploaded",
		false,
		false,
		amqp.Publishing{
			ContentType:  "text/plain",
			DeliveryMode: amqp.Persistent, // a waiting upload survives a broker restart
			Body:         body,
		},
	)
}
