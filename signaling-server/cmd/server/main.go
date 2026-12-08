/**
 * StreamLinux Signaling Server
 *
 * WebSocket-based signaling server for WebRTC connection negotiation
 * between Linux hosts and Android clients.
 *
 * Features:
 * - WebSocket signaling for SDP/ICE exchange
 * - Room-based connection management
 * - QR code generation for easy pairing
 * - LAN discovery service
 * - TLS support for secure connections
 */
package main

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"github.com/streamlinux/signaling-server/internal/discovery"
	"github.com/streamlinux/signaling-server/internal/qr"
	"github.com/streamlinux/signaling-server/internal/signaling"

	"go.uber.org/zap"
	"go.uber.org/zap/zapcore"
)

// Config holds server configuration
type Config struct {
	Host           string
	Port           int
	TLSCert        string
	TLSKey         string
	TokenTTL       time.Duration
	AllowInsecure  bool
	EnableQR       bool
	EnableMDNS     bool
	RoomTimeout    time.Duration
	Debug          bool
	AllowedOrigins []string
}

func main() {
	// Parse command line flags
	config := parseFlags()

	// Initialize logger
	logger := initLogger(config.Debug)
	defer logger.Sync()

	// Create signaling hub
	hub := signaling.NewHub(logger, config.RoomTimeout)
	signaling.SetAllowedOrigins(config.AllowedOrigins)

	// Create HTTP server and routes
	mux := http.NewServeMux()

	// WebSocket signaling endpoint
	wsHandler := func(w http.ResponseWriter, r *http.Request) {
		if !config.AllowInsecure && r.TLS == nil {
			http.Error(w, "TLS required", http.StatusUpgradeRequired)
			return
		}
		signaling.HandleWebSocket(hub, w, r, logger, signaling.WebSocketSecurity{
			RequireTLS:      !config.AllowInsecure,
			DefaultTokenTTL: config.TokenTTL,
		})
	}
	mux.HandleFunc("/ws", wsHandler)
	mux.HandleFunc("/ws/signaling", wsHandler) // Alternative path for Android client

	// Health check endpoint
	mux.HandleFunc("/health", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		w.Write([]byte(`{"status":"ok"}`))
	})

	// Room info endpoint
	mux.HandleFunc("/rooms", func(w http.ResponseWriter, r *http.Request) {
		if !requireToken(hub, w, r) {
			return
		}
		hub.HandleRoomInfo(w, r)
	})

	// Active hosts endpoint - allows clients to discover active streaming hosts
	mux.HandleFunc("/hosts", func(w http.ResponseWriter, r *http.Request) {
		if !requireToken(hub, w, r) {
			return
		}
		hub.HostsHandler(w, r)
	})
	mux.HandleFunc("/api/hosts", func(w http.ResponseWriter, r *http.Request) {
		if !requireToken(hub, w, r) {
			return
		}
		hub.HostsHandler(w, r)
	}) // Alternative path

	// Open discovery endpoint - NO token required so Android can find us during LAN scan
	mux.HandleFunc("/discover", func(w http.ResponseWriter, r *http.Request) {
		hub.HostsHandler(w, r)
	})

	// Wake-on-LAN endpoint - sends WoL magic packet to wake a suspended host
	// POST /wol  body: {"mac":"AA:BB:CC:DD:EE:FF","broadcast":"192.168.1.255","port":9}
	mux.HandleFunc("/wol", func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodOptions {
			w.WriteHeader(http.StatusOK)
			return
		}
		if r.Method != http.MethodPost {
			http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
			return
		}
		if !requireToken(hub, w, r) {
			return
		}
		handleWakeOnLAN(w, r, logger)
	})

	// QR code endpoint
	if config.EnableQR {
		qrHandler := qr.NewHandler(config.Host, config.Port, config.TLSCert != "")
		mux.HandleFunc("/qr", qrHandler.HandleQR)
		mux.HandleFunc("/qr/image", qrHandler.HandleQRImage)
	}

	// Create HTTP server
	addr := fmt.Sprintf("%s:%d", config.Host, config.Port)
	server := &http.Server{
		Addr:         addr,
		Handler:      corsMiddleware(mux, config.AllowedOrigins),
		ReadTimeout:  15 * time.Second,
		WriteTimeout: 15 * time.Second,
		IdleTimeout:  60 * time.Second,
		TLSConfig:    signaling.TLSConfig(),
	}

	// Start hub
	go hub.Run()

	// Start UDP broadcast discovery responder (no auth – LAN only)
	go startUDPDiscovery(config.Port, hub, logger)

	// Start mDNS discovery if enabled
	var mdnsServer *discovery.MDNSServer
	if config.EnableMDNS {
		var err error
		mdnsServer, err = discovery.NewMDNSServer(config.Port, logger)
		if err != nil {
			logger.Warn("Failed to create mDNS server", zap.Error(err))
		} else {
			go func() {
				if err := mdnsServer.Start(); err != nil {
					logger.Warn("mDNS server failed to start", zap.Error(err))
				}
			}()
			logger.Info("mDNS discovery enabled", zap.String("service", "_streamlinux._tcp"))
		}
	}

	// Start server
	go func() {
		logger.Info("Starting signaling server",
			zap.String("address", addr),
			zap.Bool("tls", config.TLSCert != ""),
			zap.Bool("qr", config.EnableQR),
			zap.Bool("mdns", config.EnableMDNS))

		var err error
		if config.TLSCert != "" && config.TLSKey != "" {
			err = server.ListenAndServeTLS(config.TLSCert, config.TLSKey)
		} else if config.AllowInsecure {
			err = server.ListenAndServe()
		} else {
			err = fmt.Errorf("tls required: provide -tls-cert and -tls-key or set -allow-insecure true for local USB")
		}

		if err != nil && err != http.ErrServerClosed {
			logger.Fatal("Server failed", zap.Error(err))
		}
	}()

	// Print connection info
	printConnectionInfo(config, logger)

	// Wait for interrupt signal
	quit := make(chan os.Signal, 1)
	signal.Notify(quit, syscall.SIGINT, syscall.SIGTERM)
	<-quit

	logger.Info("Shutting down server...")

	// Graceful shutdown
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	if mdnsServer != nil {
		mdnsServer.Stop()
	}

	hub.Shutdown()

	if err := server.Shutdown(ctx); err != nil {
		logger.Error("Server shutdown failed", zap.Error(err))
	}

	logger.Info("Server stopped")
}

// startUDPDiscovery listens on UDP port and responds to STREAMLINUX_DISCOVER broadcasts.
// Android clients send a UDP broadcast; the server replies with its hostname+port so
// the client can immediately connect without guessing the IP.
func startUDPDiscovery(httpPort int, hub *signaling.Hub, logger *zap.Logger) {
	addr, err := net.ResolveUDPAddr("udp4", fmt.Sprintf("0.0.0.0:%d", httpPort))
	if err != nil {
		logger.Warn("UDP discovery: failed to resolve addr", zap.Error(err))
		return
	}

	conn, err := net.ListenUDP("udp4", addr)
	if err != nil {
		// Port may already be in use by TCP – try a secondary UDP discovery port.
		secondaryAddr, _ := net.ResolveUDPAddr("udp4", fmt.Sprintf("0.0.0.0:%d", httpPort+1))
		conn, err = net.ListenUDP("udp4", secondaryAddr)
		if err != nil {
			logger.Warn("UDP discovery: cannot open socket", zap.Error(err))
			return
		}
		logger.Info("UDP discovery listening on secondary port", zap.Int("port", httpPort+1))
	} else {
		logger.Info("UDP discovery listening", zap.Int("port", httpPort))
	}
	defer conn.Close()

	hostname, _ := os.Hostname()
	if hostname == "" {
		hostname = "StreamLinux Host"
	}

	buf := make([]byte, 512)
	for {
		conn.SetReadDeadline(time.Now().Add(5 * time.Second))
		n, remoteAddr, err := conn.ReadFromUDP(buf)
		if err != nil {
			if netErr, ok := err.(net.Error); ok && netErr.Timeout() {
				continue // normal timeout, keep listening
			}
			logger.Debug("UDP discovery read error", zap.Error(err))
			continue
		}

		msg := strings.TrimSpace(string(buf[:n]))
		if msg != "STREAMLINUX_DISCOVER" {
			continue
		}

		logger.Debug("UDP discovery query from", zap.String("addr", remoteAddr.String()))

		// Include has_host so Android knows whether Python host is actually connected
		hasHost := len(hub.GetActiveHosts()) > 0
		response, _ := json.Marshal(map[string]interface{}{
			"type":     "STREAMLINUX_HOST",
			"name":     hostname,
			"port":     httpPort,
			"has_host": hasHost,
		})
		conn.WriteToUDP(response, remoteAddr)
	}
}

func parseFlags() Config {
	config := Config{}

	flag.StringVar(&config.Host, "host", "0.0.0.0", "Host to bind to")
	flag.IntVar(&config.Port, "port", 8080, "Port to listen on")
	flag.StringVar(&config.TLSCert, "tls-cert", "", "Path to TLS certificate")
	flag.StringVar(&config.TLSKey, "tls-key", "", "Path to TLS private key")
	flag.DurationVar(&config.TokenTTL, "token-ttl", 24*time.Hour, "Default token TTL for host registration")
	flag.BoolVar(&config.AllowInsecure, "allow-insecure", false, "Allow ws (insecure) for USB/local-only")
	flag.BoolVar(&config.EnableQR, "qr", true, "Enable QR code generation")
	flag.BoolVar(&config.EnableMDNS, "mdns", true, "Enable mDNS discovery")
	flag.DurationVar(&config.RoomTimeout, "room-timeout", 5*time.Minute, "Room inactivity timeout")
	flag.BoolVar(&config.Debug, "debug", false, "Enable debug logging")
	allowedOrigins := flag.String("allowed-origins", "localhost,127.0.0.1", "Comma-separated list of allowed Origin hosts (host or host:port)")

	flag.Parse()

	config.AllowedOrigins = parseAllowedOrigins(*allowedOrigins)
	return config
}

func initLogger(debug bool) *zap.Logger {
	var config zap.Config

	if debug {
		config = zap.NewDevelopmentConfig()
		config.EncoderConfig.EncodeLevel = zapcore.CapitalColorLevelEncoder
	} else {
		config = zap.NewProductionConfig()
	}

	logger, err := config.Build()
	if err != nil {
		panic(err)
	}

	return logger
}

func corsMiddleware(next http.Handler, allowed []string) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		origin := r.Header.Get("Origin")
		if origin != "" {
			if hostAllowed(origin, allowed) {
				w.Header().Set("Access-Control-Allow-Origin", origin)
				w.Header().Set("Vary", "Origin")
			} else {
				http.Error(w, "Origin not allowed", http.StatusForbidden)
				return
			}
		}

		w.Header().Set("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
		w.Header().Set("Access-Control-Allow-Headers", "Content-Type, Authorization")

		if r.Method == http.MethodOptions {
			w.WriteHeader(http.StatusOK)
			return
		}

		next.ServeHTTP(w, r)
	})
}

func printConnectionInfo(config Config, logger *zap.Logger) {
	// Get local IP addresses
	addrs, err := net.InterfaceAddrs()
	if err != nil {
		return
	}

	protocol := "ws"
	if config.TLSCert != "" {
		protocol = "wss"
	}

	logger.Info("Server listening on:")
	for _, addr := range addrs {
		if ipnet, ok := addr.(*net.IPNet); ok && !ipnet.IP.IsLoopback() {
			if ipnet.IP.To4() != nil {
				url := fmt.Sprintf("%s://%s:%d/ws", protocol, ipnet.IP.String(), config.Port)
				logger.Info("  " + url)
			}
		}
	}

	if config.EnableQR {
		logger.Info(fmt.Sprintf("QR Code available at: http://localhost:%d/qr", config.Port))
	}
}

func parseAllowedOrigins(raw string) []string {
	parts := strings.Split(raw, ",")
	hosts := make([]string, 0, len(parts))
	for _, p := range parts {
		p = strings.TrimSpace(p)
		if p == "" {
			continue
		}
		// Remove schemes if present
		if strings.HasPrefix(p, "http://") || strings.HasPrefix(p, "https://") {
			if u, err := url.Parse(p); err == nil && u.Host != "" {
				p = u.Host
			}
		}
		hosts = append(hosts, strings.ToLower(p))
	}
	if len(hosts) == 0 {
		hosts = []string{"localhost", "127.0.0.1"}
	}
	return hosts
}

func hostAllowed(origin string, allowed []string) bool {
	if origin == "" {
		return true
	}
	u, err := url.Parse(origin)
	if err != nil || u.Host == "" {
		return false
	}
	host := strings.ToLower(u.Host)
	// Remove port for comparison
	hostWithoutPort := strings.Split(host, ":")[0]
	for _, a := range allowed {
		aWithoutPort := strings.Split(a, ":")[0]
		if host == a || hostWithoutPort == aWithoutPort {
			return true
		}
	}
	// Also allow localhost and local IPs
	if host == "localhost" || strings.HasPrefix(host, "localhost:") ||
		host == "127.0.0.1" || strings.HasPrefix(host, "127.0.0.1:") ||
		strings.HasPrefix(hostWithoutPort, "10.") ||
		strings.HasPrefix(hostWithoutPort, "192.168.") {
		return true
	}
	return false
}

func tokenFromRequest(r *http.Request) string {
	authz := r.Header.Get("Authorization")
	if strings.HasPrefix(strings.ToLower(authz), "bearer ") {
		return strings.TrimSpace(authz[7:])
	}
	return r.URL.Query().Get("token")
}

func requireToken(hub *signaling.Hub, w http.ResponseWriter, r *http.Request) bool {
	token := tokenFromRequest(r)
	if token == "" {
		http.Error(w, "Token required", http.StatusUnauthorized)
		return false
	}
	if !hub.ValidateToken(token) {
		http.Error(w, "Invalid or expired token", http.StatusUnauthorized)
		return false
	}
	return true
}

// ── Wake-on-LAN ────────────────────────────────────────────────────────────

// wolRequest is the JSON body expected by the /wol endpoint.
type wolRequest struct {
	MAC       string `json:"mac"`
	Broadcast string `json:"broadcast"`
	Port      int    `json:"port"`
	Times     int    `json:"times"` // how many times to repeat (default 3)
}

// handleWakeOnLAN reads the JSON body, builds a WoL magic packet and sends it.
func handleWakeOnLAN(w http.ResponseWriter, r *http.Request, logger *zap.Logger) {
	body, err := io.ReadAll(io.LimitReader(r.Body, 512))
	if err != nil {
		http.Error(w, "Failed to read body", http.StatusBadRequest)
		return
	}

	var req wolRequest
	if err := json.Unmarshal(body, &req); err != nil {
		http.Error(w, "Invalid JSON", http.StatusBadRequest)
		return
	}

	if req.MAC == "" {
		http.Error(w, "mac is required", http.StatusBadRequest)
		return
	}

	// Defaults
	if req.Broadcast == "" {
		req.Broadcast = "255.255.255.255"
	}
	if req.Port == 0 {
		req.Port = 9
	}
	if req.Times <= 0 {
		req.Times = 3
	}

	// Build magic packet
	packet, err := buildMagicPacket(req.MAC)
	if err != nil {
		http.Error(w, "Invalid MAC address: "+err.Error(), http.StatusBadRequest)
		return
	}

	// Send packet req.Times times
	target := fmt.Sprintf("%s:%d", req.Broadcast, req.Port)
	addr, err := net.ResolveUDPAddr("udp4", target)
	if err != nil {
		http.Error(w, "Invalid broadcast address", http.StatusBadRequest)
		return
	}

	conn, err := net.DialUDP("udp4", nil, addr)
	if err != nil {
		http.Error(w, "Failed to open UDP socket", http.StatusInternalServerError)
		return
	}
	defer conn.Close()
	conn.SetWriteBuffer(1024)

	var sendErr error
	for i := 0; i < req.Times; i++ {
		if _, sendErr = conn.Write(packet); sendErr != nil {
			break
		}
	}

	if sendErr != nil {
		logger.Error("WoL send failed", zap.Error(sendErr), zap.String("mac", req.MAC))
		http.Error(w, "Failed to send WoL packet", http.StatusInternalServerError)
		return
	}

	logger.Info("WoL magic packet sent",
		zap.String("mac", req.MAC),
		zap.String("broadcast", req.Broadcast),
		zap.Int("times", req.Times))

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_ = json.NewEncoder(w).Encode(map[string]interface{}{
		"success": true,
		"mac":     req.MAC,
		"times":   req.Times,
	})
}

// buildMagicPacket creates a WoL magic packet (6×0xFF + 16×MAC bytes).
func buildMagicPacket(mac string) ([]byte, error) {
	// Normalize MAC: strip separators
	normalized := strings.NewReplacer(":", "", "-", ".", "").Replace(mac)
	if len(normalized) != 12 {
		return nil, fmt.Errorf("expected 12 hex chars after stripping, got %d", len(normalized))
	}

	macBytes := make([]byte, 6)
	for i := 0; i < 6; i++ {
		var b byte
		if _, err := fmt.Sscanf(normalized[i*2:i*2+2], "%02x", &b); err != nil {
			return nil, fmt.Errorf("invalid hex byte at position %d: %w", i, err)
		}
		macBytes[i] = b
	}

	// Build magic packet using binary.Write for proper encoding
	var buf bytes.Buffer
	preamble := [6]byte{0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF}
	if err := binary.Write(&buf, binary.BigEndian, preamble); err != nil {
		return nil, fmt.Errorf("preamble write: %w", err)
	}
	var macArr [6]byte
	copy(macArr[:], macBytes)
	for i := 0; i < 16; i++ {
		if err := binary.Write(&buf, binary.BigEndian, macArr); err != nil {
			return nil, fmt.Errorf("mac repetition write: %w", err)
		}
	}
	return buf.Bytes(), nil
}
