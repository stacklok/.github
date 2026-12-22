// Minimal GitHub REST client on fetch, so the action needs no npm install.

export function client({ token, apiUrl = "https://api.github.com" }) {
  async function request(method, path, body) {
    const response = await fetch(`${apiUrl}${path}`, {
      method,
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${token}`,
        "X-GitHub-Api-Version": "2022-11-28",
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (!response.ok) throw new Error(`${method} ${path}: ${response.status} ${await response.text()}`);
    return response.status === 204 ? null : response.json();
  }

  // Follows page numbers until a short page; pick extracts the array when the
  // endpoint wraps it (check runs come as { check_runs: [...] }).
  async function paginate(path, pick = (data) => data) {
    const items = [];
    for (let page = 1; ; page++) {
      const separator = path.includes("?") ? "&" : "?";
      const batch = pick(await request("GET", `${path}${separator}per_page=100&page=${page}`));
      items.push(...batch);
      if (batch.length < 100) return items;
    }
  }

  return { request, paginate };
}

export async function commitChecks(gh, repo, sha) {
  const commit = `/repos/${repo}/commits/${sha}`;
  const [suites, checkRuns, statuses] = await Promise.all([
    gh.paginate(`${commit}/check-suites`, (data) => data.check_suites),
    gh.paginate(`${commit}/check-runs?filter=latest`, (data) => data.check_runs),
    gh.paginate(`${commit}/status`, (data) => data.statuses),
  ]);
  return { suites, checkRuns, statuses };
}
