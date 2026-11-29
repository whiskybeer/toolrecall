package main

import (
	"errors"
	"testing"
)

// Cases mirror toolrecall/transport.py:_default_socket_path (POSIX).
func TestResolveSocketPath(t *testing.T) {
	home := func() (string, error) { return "/home/u", nil }
	noHome := func() (string, error) { return "", errors.New("no home") }
	runDirExists := func(p string) bool { return p == "/run/user/1004" }
	nothingExists := func(string) bool { return false }

	cases := []struct {
		name string
		env  map[string]string
		dir  func(string) bool
		home func() (string, error)
		want string
	}{
		{"transport wins", map[string]string{"TOOLRECALL_TRANSPORT": "/x.sock", "TOOLRECALL_UDS_PATH": "/y.sock"}, runDirExists, home, "/x.sock"},
		{"uds alias", map[string]string{"TOOLRECALL_UDS_PATH": "/y.sock"}, runDirExists, home, "/y.sock"},
		{"xdg matches uid", map[string]string{"XDG_RUNTIME_DIR": "/run/user/1004"}, runDirExists, home, "/run/user/1004/toolrecall.sock"},
		{"xdg of another uid is ignored", map[string]string{"XDG_RUNTIME_DIR": "/run/user/1000"}, runDirExists, home, "/run/user/1004/toolrecall.sock"},
		{"foreign xdg kept when own dir missing", map[string]string{"XDG_RUNTIME_DIR": "/tmp/rt"}, nothingExists, home, "/tmp/rt/toolrecall.sock"},
		{"no xdg but runtime dir exists", map[string]string{}, runDirExists, home, "/run/user/1004/toolrecall.sock"},
		{"no xdg, no runtime dir", map[string]string{}, nothingExists, home, "/home/u/.toolrecall/toolrecall.sock"},
		{"nothing at all", map[string]string{}, nothingExists, noHome, "/run/user/1004/toolrecall.sock"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			getenv := func(k string) string { return c.env[k] }
			if got := resolveSocketPath(getenv, 1004, c.dir, c.home); got != c.want {
				t.Fatalf("got %q, want %q", got, c.want)
			}
		})
	}
}
