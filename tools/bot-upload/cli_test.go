package main

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"strings"
	"testing"

	"github.com/larksuite/cli/extension/credential"
	"github.com/larksuite/cli/extension/transport"
)

// Exercise the actual CLI with fake credentials and a loopback-only transport.
type fixture struct {
	*uploader
	target *url.URL
}

func (f fixture) ResolveAccount(context.Context) (*credential.Account, error) {
	return &credential.Account{ProfileName: "sample", AppID: "cli_sample", Brand: credential.BrandFeishu, SupportedIdentities: credential.SupportsBot}, nil
}
func (f fixture) ResolveToken(_ context.Context, spec credential.TokenSpec) (*credential.Token, error) {
	if spec.Type != credential.TokenTypeTAT {
		return nil, errors.New("expected bot")
	}
	return &credential.Token{Value: "sample", Source: "test"}, nil
}
func (f fixture) ResolveInterceptor(context.Context) transport.Interceptor { return f }
func (f fixture) PreRoundTripE(req *http.Request) (func(*http.Response, error), error) {
	if req.URL.Path != endpoint {
		return nil, errors.New("unexpected request")
	}
	post, err := f.uploader.PreRoundTripE(req)
	if err != nil {
		return nil, err
	}
	req.URL.Scheme = f.target.Scheme
	req.URL.Host = f.target.Host
	req.Host = f.target.Host
	return post, nil
}

func TestPackagedCLI(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	old := os.Args
	defer func() { os.Args = old }()
	content := "example"
	received := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		message, err := io.ReadAll(r.Body)
		if err != nil || string(message) != content || r.ContentLength != int64(len(content)) ||
			r.Header.Get("Authorization") != "Bearer sample" ||
			r.Header.Get("Content-Type") != "multipart/form-data; boundary=test" {
			t.Error("incorrect authenticated upload")
		}
		received++
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, "{\"code\":0,\"data\":{\"file_key\":\"file_test\"}}")
	}))
	defer server.Close()
	addr, _ := url.Parse(server.URL)
	f := fixture{&uploader{input: strings.NewReader(content), boundary: "test", length: int64(len(content))}, addr}
	credential.Register(f)
	transport.Register(f)
	runCLI("sample", os.Stderr)
	if received != 1 || f.status != 200 || !strings.Contains(string(f.result), "file_test") {
		t.Fatalf("expected one successful request, got %d, status %d", received, f.status)
	}
}
