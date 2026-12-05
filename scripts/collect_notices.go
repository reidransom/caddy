// SPDX-License-Identifier: Apache-2.0

package main

import (
	"bufio"
	"bytes"
	"debug/buildinfo"
	"fmt"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"runtime/debug"
	"sort"
	"strings"
)

const (
	shimModule = "caddy-dns.local/digitalocean"
	shimDir    = "/src/digitalocean"
)

func main() {
	if len(os.Args) != 2 {
		fmt.Fprintln(os.Stderr, "usage: collect_notices <caddy-binary>")
		os.Exit(2)
	}
	out := bufio.NewWriter(os.Stdout)
	if err := collect(out, os.Args[1]); err != nil {
		fmt.Fprintf(os.Stderr, "collect_notices: %v\n", err)
		os.Exit(1)
	}
}

func collect(out *bufio.Writer, binary string) error {
	info, err := buildinfo.ReadFile(binary)
	if err != nil {
		return err
	}
	// xcaddy generates a main package in a temporary module named caddy.
	// Caddy itself is recorded as a versioned dependency of that module.
	if info.Main.Path != "caddy" || info.Main.Version != "(devel)" || info.Main.Replace != nil || len(info.Deps) == 0 {
		return fmt.Errorf("expected an xcaddy build, got main module %q at %q with %d dependencies", info.Main.Path, info.Main.Version, len(info.Deps))
	}
	if info.GoVersion != runtime.Version() {
		return fmt.Errorf("binary used %s; run the collector with that toolchain (running %s)", info.GoVersion, runtime.Version())
	}
	cache, err := moduleCache()
	if err != nil {
		return err
	}

	fmt.Fprintln(out, "Third-party notices for Caddy\n\nThe repository LICENSE is shipped separately.")
	stdlib := "Go standard library " + info.GoVersion
	for _, name := range []string{"LICENSE", "PATENTS"} {
		if err := writeText(out, stdlib, runtime.GOROOT(), name); err != nil {
			return err
		}
	}

	sort.Slice(info.Deps, func(i, j int) bool {
		a, b := info.Deps[i], info.Deps[j]
		if a.Path == b.Path {
			return a.Version < b.Version
		}
		return a.Path < b.Path
	})
	for _, mod := range info.Deps {
		if err := collectModule(out, cache, mod); err != nil {
			return err
		}
	}
	return out.Flush()
}

func moduleCache() (string, error) {
	if dir := os.Getenv("GOMODCACHE"); dir != "" {
		return dir, nil
	}
	raw, err := exec.Command("go", "env", "GOMODCACHE").Output()
	if err != nil {
		return "", fmt.Errorf("go env GOMODCACHE: %w", err)
	}
	dir := strings.TrimSpace(string(raw))
	if dir == "" {
		return "", fmt.Errorf("go env GOMODCACHE returned an empty path")
	}
	return dir, nil
}

func collectModule(out *bufio.Writer, cache string, mod *debug.Module) error {
	label := mod.Path + " " + mod.Version
	if rep := mod.Replace; rep != nil {
		if mod.Path == shimModule && (rep.Version == "" || rep.Version == "(devel)") && filepath.Clean(rep.Path) == shimDir {
			return nil
		}
		return fmt.Errorf("%s: unexpected replacement %q at %q", label, rep.Path, rep.Version)
	}
	if !fs.ValidPath(mod.Path) || mod.Path == "." || strings.ContainsAny(mod.Path, "!@\\:\r\n") ||
		!strings.HasPrefix(mod.Version, "v") || strings.ContainsAny(mod.Version, "!@/\\:\r\n") {
		return fmt.Errorf("invalid module cache coordinates %q at %q", mod.Path, mod.Version)
	}
	dir := filepath.Join(cache, escapeModule(mod.Path)+"@"+escapeModule(mod.Version))
	files, err := os.ReadDir(dir)
	if err != nil {
		return fmt.Errorf("%s: %w", label, err)
	}
	hasLicense := false
	for _, file := range files {
		kind := noticeKind(file.Name())
		if kind == "" || file.IsDir() {
			continue
		}
		if !file.Type().IsRegular() {
			return fmt.Errorf("%s: %s is not a regular file", label, file.Name())
		}
		if err := writeText(out, label, dir, file.Name()); err != nil {
			return err
		}
		switch kind {
		case "LICENSE", "LICENCE", "COPYING", "UNLICENSE":
			hasLicense = true
		}
	}
	if !hasLicense {
		return fmt.Errorf("%s: no license text in module root", label)
	}
	return nil
}

func noticeKind(name string) string {
	name = strings.ToUpper(name)
	for _, kind := range []string{"LICENSE", "LICENCE", "COPYING", "COPYRIGHT", "NOTICE", "PATENTS", "UNLICENSE"} {
		if suffix, ok := strings.CutPrefix(name, kind); ok && (suffix == "" || strings.ContainsRune(".-_ 0123456789", rune(suffix[0]))) {
			return kind
		}
	}
	return ""
}

// Go's module cache escapes each ASCII uppercase letter as ! plus lowercase.
func escapeModule(s string) string {
	start := strings.IndexAny(s, "ABCDEFGHIJKLMNOPQRSTUVWXYZ")
	if start < 0 {
		return s
	}
	var escaped strings.Builder
	escaped.Grow(len(s) + 1)
	escaped.WriteString(s[:start])
	for i := range len(s) - start {
		c := s[start+i]
		if 'A' <= c && c <= 'Z' {
			escaped.WriteByte('!')
			c += 'a' - 'A'
		}
		escaped.WriteByte(c)
	}
	return escaped.String()
}

func writeText(out *bufio.Writer, label, dir, name string) error {
	text, err := os.ReadFile(filepath.Join(dir, name))
	if err != nil {
		return fmt.Errorf("%s: %w", label, err)
	}
	if len(bytes.TrimSpace(text)) == 0 {
		return fmt.Errorf("%s: %s is empty", label, name)
	}
	fmt.Fprintf(out, "\n===== %s: %s =====\n\n", label, name)
	out.Write(text)
	if text[len(text)-1] != '\n' {
		out.WriteByte('\n')
	}
	return nil
}
