// gw3-btproxy turns the Bluetooth chip of a Xiaomi Gateway 3 (ZNDMWG03LM) into an
// ESPHome-compatible Bluetooth proxy for Home Assistant.
package main

import (
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"os"
	"runtime/debug"
	"time"
)

var (
	version   = "dev"
	buildTime = "" // empty in reproducible builds
	verbose   bool
)

func logf(format string, a ...any) { log.Printf(format, a...) }
func debugf(format string, a ...any) {
	if verbose {
		log.Printf(format, a...)
	}
}

func main() {
	if len(os.Args) > 1 && os.Args[1] == "zigbee" {
		log.SetFlags(log.Ltime | log.Lmicroseconds)
		zigbeeMain(os.Args[2:])
		return
	}
	serialPath := flag.String("serial", "/dev/ttyS1", "BT chip UART")
	tcpAddr := flag.String("tcp", "", "use a TCP bridge to the UART instead (host:port), for development")
	listen := flag.String("listen", ":6053", "ESPHome API listen address")
	name := flag.String("name", "", "device name (hostname style; default: gw3-btproxy- and the end of the chip address)")
	friendly := flag.String("friendly-name", "Gateway BT Proxy", "friendly name")
	mac := flag.String("mac", "", "MAC address reported to Home Assistant (default: derived from the chip address)")
	maxConn := flag.Int("max-conn", 2, "simultaneous connections (the chip allows 2)")
	active := flag.Bool("active", false, "active scanning")
	maxMTU := flag.Uint("mtu", 247, "largest ATT MTU to offer (23 = never exchange)")
	flag.StringVar(&passkeyFile, "passkeys", passkeyFile, "file of 'MAC PIN' lines: the PIN to type in when a device asks for one")
	flag.BoolVar(&verbose, "v", false, "debug logging")
	flag.Parse()

	debug.SetGCPercent(50)
	debug.SetMemoryLimit(6 << 20)
	log.SetFlags(log.Ltime | log.Lmicroseconds)

	var port io.ReadWriter
	var err error
	if *tcpAddr != "" {
		port, err = net.DialTimeout("tcp", *tcpAddr, 5*time.Second)
	} else {
		port, err = openSerial(*serialPath)
	}
	if err != nil {
		log.Fatalf("open chip port: %v", err)
	}

	bg := NewBGAPI(port)
	p := NewProxy(bg, Config{MaxConn: *maxConn, Active: *active, MaxMTU: uint16(*maxMTU)})
	srv := NewServer(p, DeviceInfo{Name: *name, FriendlyName: *friendly, Model: "Xiaomi Gateway 3 (ZNDMWG03LM)", Version: version})
	go p.Run()
	if err := p.Init(); err != nil {
		log.Fatalf("chip init: %v", err)
	}
	if srv.info.Name == "" {
		// Home Assistant's ESPHome integration needs a different name for each device, so two gateways must not
		// share one: like ESPHome's name_add_mac_suffix, the last 3 bytes of the chip address.
		srv.info.Name = fmt.Sprintf("gw3-btproxy-%06x", p.btAddr.Load()&0xFFFFFF)
	}
	srv.info.MAC = *mac
	if srv.info.MAC == "" {
		// The chip address equals the gateway's WiFi MAC, which other integrations already use as device id.
		// Set the locally administered bit so Home Assistant keeps this device separate.
		srv.info.MAC = macString(p.btAddr.Load() | 0x02<<40)
	}
	fmt.Fprintf(os.Stderr, "gw3-btproxy %s ready, BT %s, API id %s\n", version, macString(p.btAddr.Load()), srv.info.MAC)
	log.Fatal(srv.Serve(*listen))
}
