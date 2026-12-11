//go:build windows

package main

import (
	"os"
	"syscall"
	"unsafe"
)

// startedFromExplorer reports whether the program got its own fresh console window
// (double-clicked in Explorer) and writes to it directly. Under Rainmeter, cmd or
// PowerShell this is false, so the program never waits for Enter there.
func startedFromExplorer() bool {
	if fi, err := os.Stdout.Stat(); err != nil || fi.Mode()&os.ModeCharDevice == 0 {
		return false // stdout is a pipe or file
	}
	proc := syscall.NewLazyDLL("kernel32.dll").NewProc("GetConsoleProcessList")
	if proc.Find() != nil {
		return false
	}
	var ids [4]uint32
	n, _, _ := proc.Call(uintptr(unsafe.Pointer(&ids[0])), uintptr(len(ids)))
	return n == 1
}
