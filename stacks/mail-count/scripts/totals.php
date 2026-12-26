<?php
// Writes the daily totals into Nextcloud with `occ files:put` and raises one bell notification
// at each threshold, once per UTC day. Also watches that the relay answers.
// Runs as www-data beside Nextcloud. Reads the relay's totals.json read-only.

$data = getenv('DATA_DIR') ?: '/data';
$state = getenv('STATE_DIR') ?: '/state';
$user = getenv('ALERT_USER') ?: exit("ALERT_USER not set\n");
$folder = getenv('REPORT_FOLDER') ?: 'Email counts';
$limit = (int) (getenv('DAILY_LIMIT') ?: 100);
$steps = array_map('intval', explode(',', getenv('ALERT_AT') ?: '50,80'));
$relay = getenv('RELAY_HOST') ?: 'mail-count';
$health = (int) (getenv('HEALTH_PORT') ?: 2500);
$zone = new DateTimeZone(getenv('TZ') ?: 'America/New_York');
$utc = new DateTimeZone('UTC');

function occ(array $args, ?string $stdin = null): bool {
    $cmd = array_merge(['php', '/var/www/html/occ'], $args);
    $p = proc_open($cmd, [0 => ['pipe', 'r'], 1 => ['pipe', 'w'], 2 => ['redirect', 1]], $pipes);
    fwrite($pipes[0], (string) $stdin);
    fclose($pipes[0]);
    $out = stream_get_contents($pipes[1]);
    $code = proc_close($p);
    if ($code !== 0) {
        echo 'occ ', $args[0], ' failed: ', trim(substr($out, 0, 300)), "\n";
    }
    return $code === 0;
}

function notify(string $user, string $title, string $body): bool {
    return occ(['notification:generate', '-l', $body, '--', $user, $title]);
}

function report(array $totals, DateTimeZone $zone, DateTimeZone $utc, int $limit): string {
    $text = "# Email sent through Resend\n\n";
    $text .= "Resend allows $limit recipients a day, and its day runs midnight to midnight UTC. ";
    $text .= "Sent counts people Resend accepted mail for, refused counts people it turned away.\n\n";
    // An app not pointed here yet is named as not counted, never shown as zero.
    $waiting = array_filter(array_map('trim', explode(',', (string) getenv('NOT_COUNTED'))));
    if ($waiting) {
        $text .= 'Not counted yet: ' . implode(', ', $waiting)
            . ". Their mail uses the same $limit and is in no number below.\n\n";
    }
    krsort($totals);
    foreach (array_slice($totals, 0, 35, true) as $day => $apps) {
        $start = (new DateTime($day . ' 00:00', $utc))->setTimezone($zone);
        $end = (new DateTime($day . ' 00:00', $utc))->modify('+1 day')->setTimezone($zone);
        $sent = array_sum(array_column($apps, 'sent'));
        $text .= "## $day: $sent of $limit" . ($waiting ? ' counted' : '') . "\n\n";
        $text .= $start->format('D j M g:i A') . ' to ' . $end->format('D j M g:i A T') . "\n\n";
        $text .= "| App | Sent | Refused | Messages |\n|---|---|---|---|\n";
        uasort($apps, fn ($a, $b) => $b['sent'] <=> $a['sent']);
        foreach ($apps as $app => $r) {
            $text .= "| $app | {$r['sent']} | {$r['refused']} | {$r['messages']} |\n";
        }
        foreach ($waiting as $app) {
            if (!isset($apps[$app])) {
                $text .= "| $app | not counted yet | not counted yet | not counted yet |\n";
            }
        }
        $text .= "\n";
    }
    return $text;
}

$down = 0;
while (true) {
    $flags = json_decode((string) @file_get_contents("$state/flags.json"), true) ?: [];
    $totals = json_decode((string) @file_get_contents("$data/totals.json"), true) ?: [];
    $today = gmdate('Y-m-d');
    $totals[$today] ??= [];

    $apps = $totals[$today];
    $sent = array_sum(array_column($apps, 'sent'));
    rsort($steps);
    foreach ($steps as $step) {
        if ($sent < $step || isset($flags["$today:$step"])) {
            continue;
        }
        uasort($apps, fn ($a, $b) => $b['sent'] <=> $a['sent']);
        $top = array_key_first($apps);
        $title = "Email today: $sent of $limit, most from $top ({$apps[$top]['sent']})";
        if (notify($user, $title, "Passed $step. Resend's day resets at 7 or 8 PM Eastern.")) {
            // A jump past several thresholds raises one notice, the highest.
            foreach ($steps as $lower) {
                if ($lower <= $sent) {
                    $flags["$today:$lower"] = true;
                }
            }
        }
        break;
    }

    $sock = @fsockopen($relay, $health, $errno, $errstr, 5);
    if ($sock) {
        fclose($sock);
        $down = 0;
        unset($flags['relay-down']);
    } elseif (++$down >= 2 && !isset($flags['relay-down'])) {
        if (notify($user, 'The mail counter is not answering', 'Sign-in mail is failing until it is back or the apps are switched to Resend directly.')) {
            $flags['relay-down'] = true;
        }
    }

    $text = report($totals, $zone, $utc, $limit);
    $hash = hash('sha256', $text);
    if (($flags['report'] ?? '') !== $hash) {
        occ(['files:mkdir', "$user/files/$folder"]);
        if (occ(['files:put', '-', "$user/files/$folder/Email counts.md"], $text)) {
            $flags['report'] = $hash;
        }
    }

    $flags = array_filter($flags, fn ($k) => !preg_match('/^\d{4}-/', $k) || str_starts_with($k, $today), ARRAY_FILTER_USE_KEY);
    file_put_contents("$state/flags.json", json_encode($flags));
    if (getenv('ONCE')) {
        break;
    }
    sleep((int) (getenv('INTERVAL') ?: 60));
}
