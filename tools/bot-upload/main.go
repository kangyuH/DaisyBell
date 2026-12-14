// Command bot-upload binds one multipart stream to the operator's Feishu
// bot profile. The official CLI owns authentication and all HTTP requests.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"regexp"
	"strconv"
	"sync/atomic"

	"github.com/larksuite/cli/cmd"
	"github.com/larksuite/cli/extension/transport"
)

const endpoint = "/open-apis/im/v1/files"
const maxResponse = 64 << 10

type uploader struct {
	input    io.Reader
	length   int64
	boundary string
	used     atomic.Bool
	status   int
	result   []byte
}

func (u *uploader) Name() string                                             { return "bot-upload" }
func (u *uploader) ResolveInterceptor(context.Context) transport.Interceptor { return u }
func (u *uploader) PreRoundTrip(*http.Request) func(*http.Response, error)   { return nil }

// Supply the streaming request body through the supported CLI transport
// extension. Leave authentication, security headers and routing unchanged.
func (u *uploader) PreRoundTripE(r *http.Request) (func(*http.Response, error), error) {
	if r.URL.Path != endpoint {
		if u.used.Load() || r.URL.Scheme != "https" || (r.URL.Host != "open.feishu.cn" && r.URL.Host != "accounts.feishu.cn") {
			return nil, errors.New("unexpected request")
		}
		return nil, nil
	}
	if r.Method != "POST" || r.URL.Scheme != "https" || r.URL.Host != "open.feishu.cn" ||
		r.URL.User != nil || r.URL.EscapedPath() != endpoint || u.used.Swap(true) {
		return nil, errors.New("invalid or repeated upload")
	}
	r.Body = io.NopCloser(io.LimitReader(u.input, u.length))
	r.ContentLength = u.length
	r.GetBody = nil
	r.TransferEncoding = nil
	r.Header.Del("Content-Length")
	r.Header.Set("Content-Type", "multipart/form-data; boundary="+u.boundary)
	return func(resp *http.Response, err error) {
		if err != nil || resp == nil || resp.Body == nil {
			return
		}
		u.status = resp.StatusCode
		body, readErr := io.ReadAll(io.LimitReader(resp.Body, maxResponse+1))
		resp.Body.Close()
		if readErr != nil || len(body) > maxResponse {
			body = nil
		}
		resp.Body = io.NopCloser(bytes.NewReader(body))
		u.result = body
	}, nil
}

func main() {
	if len(os.Args) != 4 {
		os.Exit(2)
	}
	profile, boundary := os.Args[1], os.Args[2]
	n, err := strconv.ParseInt(os.Args[3], 10, 64)
	if err != nil || n <= 0 || n > 30004096 || !regexp.MustCompile("^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$").MatchString(profile) ||
		!regexp.MustCompile("^[0-9a-f]{48}$").MatchString(boundary) {
		os.Exit(2)
	}
	relay := &uploader{input: os.Stdin, length: n, boundary: boundary}
	transport.Register(relay)
	runCLI(profile, io.Discard)
	if !relay.used.Load() {
		os.Exit(3)
	}
	if relay.status == 0 {
		os.Exit(4)
	}
	// Keep the subprocess protocol independent of CLI output formatting.
	var result struct {
		Code *int `json:"code"`
		Data struct {
			Key string `json:"file_key"`
		} `json:"data"`
	}
	if json.Unmarshal(relay.result, &result) != nil {
		os.Exit(5)
	}
	json.NewEncoder(os.Stdout).Encode(map[string]any{"http_status": relay.status, "code": result.Code, "data": result.Data})
}

func runCLI(profile string, diagnostics io.Writer) {
	os.Args = []string{"lark-cli", "api", "POST", endpoint, "--as", "bot", "--profile", profile, "--data", "{}", "--format", "json"}
	cmd.ExecuteWithOptions(cmd.WithIO(bytes.NewReader(nil), io.Discard, diagnostics))
}
