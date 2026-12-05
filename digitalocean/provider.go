// SPDX-License-Identifier: Apache-2.0

// Package digitalocean registers the MIT-licensed libdns DigitalOcean backend with Caddy.
package digitalocean

import (
	"github.com/caddyserver/caddy/v2"
	"github.com/caddyserver/caddy/v2/caddyconfig/caddyfile"
	backend "github.com/libdns/digitalocean"
)

func init() {
	caddy.RegisterModule(&Provider{})
}

// Provider adapts Caddy configuration without reimplementing any DNS operations.
type Provider struct {
	*backend.Provider `json:"-"`
	Token             string `json:"auth_token,omitempty"`
}

func (*Provider) CaddyModule() caddy.ModuleInfo {
	return caddy.ModuleInfo{ID: "dns.providers.digitalocean", New: func() caddy.Module { return &Provider{} }}
}

func (p *Provider) Provision(caddy.Context) error {
	p.Provider = &backend.Provider{APIToken: caddy.NewReplacer().ReplaceAll(p.Token, "")}
	return nil
}

func (p *Provider) UnmarshalCaddyfile(d *caddyfile.Dispenser) error {
	d.Next()
	var token string
	if d.CountRemainingArgs() > 0 && !d.AllArgs(&token) {
		return d.ArgErr()
	}
	for depth := d.Nesting(); d.NextBlock(depth); {
		if d.Val() != "api_token" {
			return d.Errf("unknown DigitalOcean option %q", d.Val())
		}
		if token != "" {
			return d.Err("DigitalOcean API token supplied more than once")
		}
		if !d.AllArgs(&token) {
			return d.ArgErr()
		}
	}
	if token == "" {
		return d.Err("DigitalOcean API token required")
	}
	p.Token = token
	return nil
}

var (
	_ caddy.Provisioner     = (*Provider)(nil)
	_ caddyfile.Unmarshaler = (*Provider)(nil)
)
