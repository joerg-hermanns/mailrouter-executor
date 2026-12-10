#Requires -Version 5.1
<#
.SYNOPSIS
    MailRouter Executor - template for your own mail scripts.

.DESCRIPTION
    Copy this file (e.g. to scripts\invoice-import.ps1), add a command for it in config.yaml and write your
    logic between the markers ">>> YOUR LOGIC" and "<<< END OF YOUR LOGIC" at the end of the file.
    Everything above it reads the mail for you and offers these variables and functions:

    Variables
      $Mail         the mail - .From .To .Cc .Bcc .ReplyTo .Subject .Date .MessageId .TextBody .HtmlBody
                    .Headers .Attachments .HasEml (see Read-MailFile)
      $MailParams   the "params" of the MailRouter rule plus extra script arguments (hashtable, see Get-MailParam)
      $Eml $Json $JobDir $JobId $Client $Command $Subject $Sender $SenderName $Rule $Mailbox $Received
      $MessageId $Link $Message
                    the values the executor passes (empty if not available)

    Functions (each with examples: Get-Help <name> -Examples after dot-sourcing, or read the source)
      Read-MailFile           read any .eml file
      Get-MailSender          sender (From)
      Get-MailRecipient       recipients (To / Cc / Bcc)
      Get-MailSubject         subject
      Get-MailBody            body as text or HTML
      Get-MailHeader          header lines
      Get-MailAttachment      list / filter attachments
      Save-MailAttachment     save attachments to a folder
      Test-MailContent        check subject / body / headers / ... with a regex, wildcard or plain text
      Find-MailContent        same, but returns what was found (e.g. to extract an order number)
      Test-MailHeader         check one header
      Get-MailParam           a parameter of the MailRouter rule with a default
      Get-SafeFileName        turn any text into a valid file name
      Write-Log               write a line to the job's output (stdout.txt / MailRouter log)

    config.yaml of the executor:
      commands:
        invoice-import:
          powershell: scripts/invoice-import.ps1
          args: ["-Eml", "{eml}", "-Json", "{json}"]   # optional: every value also arrives as MRX_* variable
          timeout: 120

    In MailRouter, the rule's "params" arrive in $MailParams, e.g.  params: {target: "D:\\Invoices"}
    -> Get-MailParam target

    Test it by hand with any saved mail (.eml - e.g. "Save as" / drag a mail from Outlook or Thunderbird):
      powershell -NoProfile -ExecutionPolicy Bypass -File .\invoice-import.ps1 -Eml C:\Temp\test.eml -target D:\Temp\out

    Exit code 0 = success. "exit 1" or an uncaught error is reported to MailRouter as a failure.
    Written for Windows PowerShell 5.1 (what the executor starts for "powershell:"), no extra modules needed.
#>
param(
    [string]$Eml,           # path of the complete mail (.eml) - empty if MailRouter sends metadata only
    [string]$Json,          # path of mail.json (mail data and rule parameters)
    [string]$JobDir,        # folder of this job (also the current directory)
    [string]$JobId,
    [string]$Client,        # name of the MailRouter instance
    [string]$Command,       # name of the command in config.yaml
    [string]$Subject,
    [string]$Sender,        # sender address
    [string]$SenderName,
    [string]$Rule,          # name of the MailRouter rule
    [string]$Mailbox,
    [string]$Received,      # time received (ISO 8601)
    [string]$MessageId,     # Internet message id
    [string]$Link,          # link to the mail in Outlook on the web
    [string]$Message        # "message" text of the rule
)
# Further arguments ("-Name", "value") end up in $args and are added to $MailParams.

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false) } catch { }   # umlauts in the output


# =====================================================================================================
#  MIME parser (reads the .eml) - normally nothing to change here
# =====================================================================================================
class MimeTools {
    # Latin-1 maps every byte 1:1 to a char: the raw mail is handled as string and turned back into bytes exactly
    static [System.Text.Encoding] $Latin1 = [System.Text.Encoding]::GetEncoding(28591)

    static [System.Text.Encoding] GetEncoding([string]$charset) {
        if ([string]::IsNullOrWhiteSpace($charset)) { return $null }
        $cs = $charset.Trim().Trim('"').ToLowerInvariant()
        if ($cs -eq 'utf8') { $cs = 'utf-8' }
        if ($cs -in 'iso-8859-1', 'latin1', 'us-ascii', 'ascii') { $cs = 'windows-1252' }   # as mail programs do
        try { return [System.Text.Encoding]::GetEncoding($cs) } catch { return $null }
    }

    # bytes -> text; without (known) charset: UTF-8 if valid, otherwise Windows-1252
    static [string] DecodeBytes([byte[]]$bytes, [string]$charset) {
        if ($null -eq $bytes -or $bytes.Length -eq 0) { return '' }
        $enc = [MimeTools]::GetEncoding($charset)
        if ($null -ne $enc -and $enc.CodePage -ne 1252) { return $enc.GetString($bytes) }
        try { return [System.Text.UTF8Encoding]::new($false, $true).GetString($bytes) }
        catch { return [System.Text.Encoding]::GetEncoding(1252).GetString($bytes) }
    }

    static [byte[]] Base64([string]$s) {
        $c = [regex]::Replace($s, '[^A-Za-z0-9+/]', '')
        $rest = $c.Length % 4
        if ($rest -eq 1) { $c = $c.Substring(0, $c.Length - 1) } elseif ($rest -gt 1) { $c += '=' * (4 - $rest) }
        try { return [Convert]::FromBase64String($c) } catch { return [byte[]]::new(0) }
    }

    static [byte[]] QuotedPrintable([string]$s, [bool]$header) {
        if ($header) { $s = $s.Replace('_', ' ') }
        $s = [regex]::Replace($s, '=[ \t]*\r?\n', '')
        $s = [regex]::Replace($s, '=([0-9A-Fa-f]{2})', [System.Text.RegularExpressions.MatchEvaluator] {
                param($m) [string][char][Convert]::ToInt32($m.Groups[1].Value, 16) })
        return [MimeTools]::Latin1.GetBytes($s)
    }

    static [string] PercentDecode([string]$s) {
        return [regex]::Replace($s, '%([0-9A-Fa-f]{2})', [System.Text.RegularExpressions.MatchEvaluator] {
                param($m) [string][char][Convert]::ToInt32($m.Groups[1].Value, 16) })
    }

    # raw 8-bit text in a header (UTF-8 or Windows-1252) -> text
    static [string] Decode8Bit([string]$s) {
        if ($null -eq $s) { return '' }
        if ($s -match '[\u0080-\u00FF]') { return [MimeTools]::DecodeBytes([MimeTools]::Latin1.GetBytes($s), '') }
        return $s
    }

    # "=?utf-8?Q?M=C3=BCller?=" (RFC 2047) -> "Mueller" with umlaut; adjacent words are joined
    static [string] DecodeWords([string]$s) {
        if ($null -eq $s -or $s.IndexOf('=?') -lt 0) { return $s }
        $s = [regex]::Replace($s, '(\?=)[ \t\r\n]+(?==\?)', '$1')
        $out = [System.Text.StringBuilder]::new()
        $buf = [System.Collections.Generic.List[byte]]::new()
        $bufCharset = ''
        $pos = 0
        foreach ($m in [regex]::Matches($s, '=\?([^?\s]+)\?([BbQq])\?([^?\s]*)\?=')) {
            $cs = $m.Groups[1].Value.Split('*')[0].ToLowerInvariant()
            if ($m.Index -gt $pos -or $cs -ne $bufCharset) {
                [void]$out.Append([MimeTools]::DecodeBytes($buf.ToArray(), $bufCharset))
                $buf.Clear()
                [void]$out.Append($s.Substring($pos, $m.Index - $pos))
            }
            if ($m.Groups[2].Value -eq 'B') { $bytes = [MimeTools]::Base64($m.Groups[3].Value) }
            else { $bytes = [MimeTools]::QuotedPrintable($m.Groups[3].Value, $true) }
            $buf.AddRange($bytes)
            $bufCharset = $cs
            $pos = $m.Index + $m.Length
        }
        [void]$out.Append([MimeTools]::DecodeBytes($buf.ToArray(), $bufCharset))
        [void]$out.Append($s.Substring($pos))
        return $out.ToString()
    }

    static [string] DecodeHeader([string]$s) {
        return [MimeTools]::DecodeWords([MimeTools]::Decode8Bit($s)).Trim()
    }

    # 'text/plain; charset="utf-8"; name*=utf-8''%C3%A4.txt' -> @{ '' = 'text/plain'; charset = 'utf-8'; name = ... }
    # (quoted values, RFC 2231 continuations name*0*= name*1*= and charsets)
    static [hashtable] ParseValue([string]$value) {
        $result = @{ '' = '' }
        if ([string]::IsNullOrWhiteSpace($value)) { return $result }
        $semi = $value.IndexOf(';')
        if ($semi -lt 0) { $result[''] = $value.Trim().Trim('"').ToLowerInvariant(); return $result }
        $result[''] = $value.Substring(0, $semi).Trim().Trim('"').ToLowerInvariant()
        $segments = @{}
        foreach ($m in [regex]::Matches($value.Substring($semi), ';\s*([^=\s;]+)\s*=\s*("(?:[^"\\]|\\.)*"?|[^;]*)')) {
            $val = $m.Groups[2].Value.Trim()
            if ($val.StartsWith('"')) {
                $val = $val.Substring(1)
                if ($val.EndsWith('"')) { $val = $val.Substring(0, $val.Length - 1) }
                $val = [regex]::Replace($val, '\\(.)', '$1')
            }
            $k = [regex]::Match($m.Groups[1].Value.ToLowerInvariant(), '^([^*]+)(?:\*(\d+))?(\*)?$')
            if (-not $k.Success) { continue }
            $name = $k.Groups[1].Value
            $index = -1
            if ($k.Groups[2].Success) { $index = [int]$k.Groups[2].Value }
            if (-not $segments.ContainsKey($name)) { $segments[$name] = [System.Collections.Generic.List[object]]::new() }
            $segments[$name].Add([pscustomobject]@{ Index = $index; Encoded = $k.Groups[3].Success; Value = $val })
        }
        foreach ($name in $segments.Keys) {
            $all = @($segments[$name])
            $ext = @($all | Where-Object { $_.Encoded -or $_.Index -ge 0 } | Sort-Object Index)
            if ($ext.Count -eq 0) { $result[$name] = $all[0].Value; continue }
            $charset = ''
            $bytes = [System.Collections.Generic.List[byte]]::new()
            for ($i = 0; $i -lt $ext.Count; $i++) {
                $v = $ext[$i].Value
                if ($ext[$i].Encoded) {
                    if ($i -eq 0) {
                        $q = $v.Split([char[]]@([char]39), 3)        # charset'language'text
                        if ($q.Count -eq 3) { $charset = $q[0]; $v = $q[2] }
                    }
                    $v = [MimeTools]::PercentDecode($v)
                }
                $bytes.AddRange([MimeTools]::Latin1.GetBytes($v))
            }
            $result[$name] = [MimeTools]::DecodeBytes($bytes.ToArray(), $charset)
        }
        return $result
    }
}

class MimePart {
    [System.Collections.Generic.List[object]]$Headers = [System.Collections.Generic.List[object]]::new()
    [string]$ContentType = 'text/plain'
    [hashtable]$TypeParams = @{}
    [string]$Disposition = ''
    [hashtable]$DispParams = @{}
    [string]$TransferEncoding = ''
    [string]$RawBody = ''            # the body as it is in the mail (Latin-1 string = original bytes)
    [System.Collections.Generic.List[object]]$Parts = [System.Collections.Generic.List[object]]::new()
    [object]$Message = $null         # for an attached mail (message/rfc822): its parsed MimePart

    static [MimePart] Parse([string]$raw) { return [MimePart]::ParseDepth($raw, 0) }

    static [MimePart] ParseDepth([string]$raw, [int]$depth) {
        $p = [MimePart]::new()
        $head = $raw
        $body = ''
        if ($raw.StartsWith("`r`n")) { $head = ''; $body = $raw.Substring(2) }
        elseif ($raw.StartsWith("`n")) { $head = ''; $body = $raw.Substring(1) }
        else {
            $a = $raw.IndexOf("`r`n`r`n")
            $b = $raw.IndexOf("`n`n")
            if ($a -ge 0 -and ($b -lt 0 -or $a -le $b)) { $head = $raw.Substring(0, $a); $body = $raw.Substring($a + 4) }
            elseif ($b -ge 0) { $head = $raw.Substring(0, $b); $body = $raw.Substring($b + 2) }
        }
        foreach ($line in [regex]::Split($head, '\r?\n')) {
            if ($line -match '^[ \t]' -and $p.Headers.Count -gt 0) {
                $last = $p.Headers[$p.Headers.Count - 1]
                $last.Value += ' ' + $line.TrimStart()
            }
            elseif ($line -match '^([^:\s]+)[ \t]*:(.*)$') {
                $p.Headers.Add([pscustomobject]@{ Name = $Matches[1]; Value = $Matches[2].Trim() })
            }
        }
        $ct = [MimeTools]::ParseValue($p.RawHeader('Content-Type'))
        if ($ct[''] -match '^[\w.+-]+/[\w.+-]+$') { $p.ContentType = $ct['']; $p.TypeParams = $ct }
        $cd = [MimeTools]::ParseValue($p.RawHeader('Content-Disposition'))
        $p.Disposition = $cd['']
        $p.DispParams = $cd
        $p.TransferEncoding = $p.RawHeader('Content-Transfer-Encoding').Trim().ToLowerInvariant()

        $boundary = [string]$p.TypeParams['boundary']
        if ($depth -lt 40 -and $p.ContentType.StartsWith('multipart/') -and $boundary) {
            $ms = [regex]::Matches($body, '(?m)^--' + [regex]::Escape($boundary) + '(--)?[ \t]*\r?$')
            for ($i = 0; $i -lt $ms.Count; $i++) {
                if ($ms[$i].Groups[1].Success) { break }                       # closing boundary
                $start = $ms[$i].Index + $ms[$i].Length
                if ($start -lt $body.Length -and $body[$start] -eq "`n") { $start++ }
                $end = $body.Length
                if ($i + 1 -lt $ms.Count) { $end = $ms[$i + 1].Index }
                $chunk = $body.Substring($start, [Math]::Max(0, $end - $start))
                if ($chunk.EndsWith("`r`n")) { $chunk = $chunk.Substring(0, $chunk.Length - 2) }
                elseif ($chunk.EndsWith("`n")) { $chunk = $chunk.Substring(0, $chunk.Length - 1) }
                if ($i + 1 -lt $ms.Count -or $chunk.Trim()) { $p.Parts.Add([MimePart]::ParseDepth($chunk, $depth + 1)) }
            }
        }
        else {
            $p.RawBody = $body
            if ($depth -lt 40 -and $p.ContentType -eq 'message/rfc822') {
                $p.Message = [MimePart]::ParseDepth([MimeTools]::Latin1.GetString($p.Content()), $depth + 1)
            }
        }
        return $p
    }

    # first header with this name, undecoded ('' if missing)
    [string] RawHeader([string]$name) {
        foreach ($h in $this.Headers) { if ($h.Name -eq $name) { return $h.Value } }
        return ''
    }

    # first header with this name, decoded
    [string] Header([string]$name) { return [MimeTools]::DecodeHeader($this.RawHeader($name)) }

    # the content as bytes (base64 / quoted-printable decoded)
    [byte[]] Content() {
        if ($this.TransferEncoding -eq 'base64') { return [MimeTools]::Base64($this.RawBody) }
        if ($this.TransferEncoding -eq 'quoted-printable') { return [MimeTools]::QuotedPrintable($this.RawBody, $false) }
        return [MimeTools]::Latin1.GetBytes($this.RawBody)
    }

    # the content as text (charset of the part)
    [string] Text() { return [MimeTools]::DecodeBytes($this.Content(), [string]$this.TypeParams['charset']) }

    # file name from Content-Disposition (filename) or Content-Type (name); '' if none
    [string] FileName() {
        $n = [string]$this.DispParams['filename']
        if (-not $n) { $n = [string]$this.TypeParams['name'] }
        return [MimeTools]::DecodeHeader($n)
    }
}


# =====================================================================================================
#  Internal helpers
# =====================================================================================================
function Get-MimeLeafPart($Part) {
    if ($Part.Parts.Count -gt 0) { foreach ($c in $Part.Parts) { Get-MimeLeafPart $c } } else { $Part }
}

function Test-MimeBodyPart($Part) {
    ($Part.ContentType -eq 'text/plain' -or $Part.ContentType -eq 'text/html') -and
    $Part.Disposition -ne 'attachment' -and -not $Part.FileName()
}

function Get-MimeExtension([string]$ContentType) {
    $map = @{ 'application/pdf' = '.pdf'; 'image/png' = '.png'; 'image/jpeg' = '.jpg'; 'image/gif' = '.gif'
        'text/plain' = '.txt'; 'text/html' = '.html'; 'text/calendar' = '.ics'; 'message/rfc822' = '.eml'
        'application/zip' = '.zip'; 'application/xml' = '.xml'; 'text/xml' = '.xml'; 'application/json' = '.json'
        'text/csv' = '.csv'
    }
    if ($map.ContainsKey($ContentType)) { $map[$ContentType] } else { '.bin' }
}

function New-MailAddressInfo([string]$Name, [string]$Address) {
    $o = [pscustomobject]@{ Name = "$Name".Trim().Trim('"'); Address = "$Address".Trim() }
    $o | Add-Member -MemberType ScriptMethod -Name ToString -Force -Value {
        if ($this.Name) { '{0} <{1}>' -f $this.Name, $this.Address } else { $this.Address } }
    $o
}

function ConvertTo-MailAddressList([string]$Raw) {
    if ([string]::IsNullOrWhiteSpace($Raw)) { return }
    $value = [MimeTools]::Decode8Bit($Raw)
    try {
        $collection = [System.Net.Mail.MailAddressCollection]::new()
        $collection.Add($value)
        foreach ($a in $collection) { New-MailAddressInfo ([MimeTools]::DecodeWords($a.DisplayName)) $a.Address }
    }
    catch {
        # unusual syntax (groups, broken quotes): take the plain addresses
        foreach ($m in [regex]::Matches($value, '[^\s<>,;:"()]+@[^\s<>,;:"()]+')) { New-MailAddressInfo '' $m.Value }
    }
}

function ConvertTo-MailDate([string]$Raw) {
    if ([string]::IsNullOrWhiteSpace($Raw)) { return $null }
    $d = [DateTimeOffset]::MinValue
    $culture = [Globalization.CultureInfo]::InvariantCulture
    if ($Raw -match '^\d{4}-\d\d-\d\dT' -and [DateTimeOffset]::TryParse($Raw, $culture, 'AssumeUniversal', [ref]$d)) { return $d }
    $s = [regex]::Replace($Raw, '\([^)]*\)', '').Trim()
    $s = [regex]::Replace($s, '^[A-Za-z]{3},\s*', '')
    $s = [regex]::Replace($s, '\s+(GMT|UT|UTC|Z)$', ' +0000')
    $s = [regex]::Replace($s, '\s+([+-])(\d\d)(\d\d)$', ' $1$2:$3')
    $s = [regex]::Replace($s, '\s+', ' ')
    foreach ($format in 'd MMM yyyy H:mm:ss zzz', 'd MMM yyyy H:mm zzz') {
        if ([DateTimeOffset]::TryParseExact($s, $format, $culture, 'None', [ref]$d)) { return $d }
    }
    return $null
}

function ConvertFrom-MailHtml([string]$Html) {
    $t = [regex]::Replace($Html, '(?is)<(script|style|head)\b.*?</\1\s*>', '')
    $t = [regex]::Replace($t, '(?i)<br\s*/?>|</(p|div|tr|li|h[1-6]|table)\s*>', "`r`n")
    $t = [regex]::Replace($t, '(?s)<[^>]*>', '')
    $t = [System.Net.WebUtility]::HtmlDecode($t)
    $t = [regex]::Replace($t, '[ \t\u00A0]+', ' ')
    $t = [regex]::Replace($t, '(\r?\n[ \t]*){3,}', "`r`n`r`n")
    $t.Trim()
}

function New-MailAttachmentInfo($Part, [int]$Number, [string]$EmbeddedIn) {
    $name = $Part.FileName()
    if (-not $name -and $Part.Message) {
        $name = [MimeTools]::DecodeHeader($Part.Message.RawHeader('Subject'))
        if ($name) { $name += '.eml' }
    }
    if (-not $name) { $name = "attachment-$Number" + (Get-MimeExtension $Part.ContentType) }
    [byte[]]$bytes = $Part.Content()
    $contentId = $Part.RawHeader('Content-ID').Trim().Trim([char[]]'<>')
    [pscustomobject]@{
        FileName    = $name
        ContentType = $Part.ContentType
        Size        = $bytes.Length
        IsInline    = $Part.Disposition -ne 'attachment' -and ($Part.Disposition -eq 'inline' -or [bool]$contentId)
        ContentId   = $contentId
        IsMail      = $null -ne $Part.Message            # an attached mail (.eml)
        EmbeddedIn  = $EmbeddedIn                        # subject of the attached mail it comes from (or '')
        Bytes       = $bytes
        Part        = $Part
    }
}

function Get-MimeAttachmentList($Root, [switch]$IncludeEmbeddedMails, [string]$EmbeddedIn = '') {
    $n = 0
    foreach ($leaf in @(Get-MimeLeafPart $Root)) {
        if ($leaf.ContentType.StartsWith('multipart/') -or (Test-MimeBodyPart $leaf)) { continue }
        $n++
        New-MailAttachmentInfo $leaf $n $EmbeddedIn
        if ($IncludeEmbeddedMails -and $leaf.Message) {
            Get-MimeAttachmentList $leaf.Message -IncludeEmbeddedMails -EmbeddedIn ([MimeTools]::DecodeHeader($leaf.Message.RawHeader('Subject')))
        }
    }
}

function Get-MailFieldValue($Mail, [string]$Field) {
    switch ($Field) {
        'Subject' { $Mail.Subject }
        'Body' { $Mail.TextBody }
        'HtmlBody' { $Mail.HtmlBody }
        'From' { if ($Mail.From) { $Mail.From.ToString() } }
        'To' { foreach ($a in @($Mail.To)) { if ($a) { $a.ToString() } } }
        'Cc' { foreach ($a in @($Mail.Cc)) { if ($a) { $a.ToString() } } }
        'Recipients' { foreach ($a in @($Mail.To) + @($Mail.Cc) + @($Mail.Bcc)) { if ($a) { $a.ToString() } } }
        'Headers' { foreach ($h in @($Mail.Headers)) { '{0}: {1}' -f $h.Name, $h.Value } }
        'AttachmentNames' { foreach ($a in @($Mail.Attachments)) { $a.FileName } }
    }
}

function New-MailFromMetadata {
    # without .eml (rule with send_eml: false) only the data from mail.json is known
    $body = ''
    if ($script:MailJson -and $script:MailJson.mail.body) { $body = [string]$script:MailJson.mail.body }
    $isHtml = $body -match '(?i)<(html|body|div|p|br|table)\b'
    $from = $null
    if ($Sender) { $from = New-MailAddressInfo $SenderName $Sender }
    [pscustomobject]@{
        PSTypeName = 'MailRouter.Mail'; HasEml = $false; Path = ''
        From = $from; Sender = $null; To = @(); Cc = @(); Bcc = @(); ReplyTo = @()
        Subject = $Subject; Date = (ConvertTo-MailDate $Received); MessageId = $MessageId
        TextBody = $(if ($isHtml) { ConvertFrom-MailHtml $body } else { $body })
        HtmlBody = $(if ($isHtml) { $body } else { '' })
        Headers = @(); Attachments = @(); Root = $null
    }
}


# =====================================================================================================
#  Functions for your logic
# =====================================================================================================
function Read-MailFile {
    <#
    .SYNOPSIS
        Reads an .eml file and returns the mail object (the same kind of object as $Mail).
    .DESCRIPTION
        Properties: From, Sender, To, Cc, Bcc, ReplyTo (addresses with .Name and .Address), Subject,
        Date (DateTimeOffset or $null), MessageId, TextBody, HtmlBody, Headers (.Name / .Value),
        Attachments (see Get-MailAttachment), HasEml, Path, Root (the parsed MIME structure).
        If the mail has only an HTML body, TextBody is the text of the HTML.
    .EXAMPLE
        $Mail = Read-MailFile 'C:\Temp\test.eml'
        $Mail.Subject
    .EXAMPLE
        # read an attached mail (e.g. a forwarded one) and check its sender
        $inner = Get-MailAttachment | Where-Object IsMail | Select-Object -First 1
        if ($inner) {
            $file = $inner | Save-MailAttachment $JobDir
            (Read-MailFile $file.FullName).From.Address
        }
    #>
    param([Parameter(Mandatory, Position = 0)][string]$Path)
    $full = (Resolve-Path -LiteralPath $Path).ProviderPath
    $root = [MimePart]::Parse([MimeTools]::Latin1.GetString([IO.File]::ReadAllBytes($full)))
    $leaves = @(Get-MimeLeafPart $root)
    $text = @($leaves | Where-Object { $_.ContentType -eq 'text/plain' -and (Test-MimeBodyPart $_) } |
            ForEach-Object { $_.Text() }) -join "`r`n"
    $htmlPart = $leaves | Where-Object { $_.ContentType -eq 'text/html' -and (Test-MimeBodyPart $_) } | Select-Object -First 1
    $html = ''
    if ($htmlPart) { $html = $htmlPart.Text() }
    if (-not $text.Trim() -and $html) { $text = ConvertFrom-MailHtml $html }
    [pscustomobject]@{
        PSTypeName  = 'MailRouter.Mail'
        HasEml      = $true
        Path        = $full
        From        = (@(ConvertTo-MailAddressList $root.RawHeader('From')) | Select-Object -First 1)
        Sender      = (@(ConvertTo-MailAddressList $root.RawHeader('Sender')) | Select-Object -First 1)
        To          = @(ConvertTo-MailAddressList $root.RawHeader('To'))
        Cc          = @(ConvertTo-MailAddressList $root.RawHeader('Cc'))
        Bcc         = @(ConvertTo-MailAddressList $root.RawHeader('Bcc'))
        ReplyTo     = @(ConvertTo-MailAddressList $root.RawHeader('Reply-To'))
        Subject     = $root.Header('Subject')
        Date        = (ConvertTo-MailDate $root.RawHeader('Date'))
        MessageId   = $root.RawHeader('Message-ID').Trim()
        TextBody    = $text
        HtmlBody    = $html
        Headers     = @(foreach ($h in $root.Headers) { [pscustomobject]@{ Name = $h.Name; Value = [MimeTools]::DecodeHeader($h.Value) } })
        Attachments = @(Get-MimeAttachmentList $root)
        Root        = $root
    }
}

function Get-MailSender {
    <#
    .SYNOPSIS
        The sender (From header) as object with .Name and .Address - or only the address.
    .EXAMPLE
        Get-MailSender                      # "Joerg Mustermann <jm@example.com>" (when printed)
    .EXAMPLE
        if ((Get-MailSender -AddressOnly) -like '*@supplier.example') { Write-Log 'mail from our supplier' }
    .EXAMPLE
        $domain = (Get-MailSender -AddressOnly).Split('@')[-1]
    #>
    param([switch]$AddressOnly, [object]$Mail = $script:Mail)
    if (-not $Mail.From) { return }
    if ($AddressOnly) { $Mail.From.Address } else { $Mail.From }
}

function Get-MailRecipient {
    <#
    .SYNOPSIS
        Recipients of the mail: To, Cc, Bcc or All (default). Objects with .Name and .Address.
    .DESCRIPTION
        Bcc is only known if the .eml contains it (normally not for received mails).
    .EXAMPLE
        Get-MailRecipient -Type To -AddressOnly
    .EXAMPLE
        if (Get-MailRecipient -AddressOnly | Where-Object { $_ -eq 'invoices@example.com' }) { ... }
    .EXAMPLE
        "Recipients: " + ((Get-MailRecipient) -join ', ')
    #>
    param([ValidateSet('To', 'Cc', 'Bcc', 'All')][string]$Type = 'All', [switch]$AddressOnly, [object]$Mail = $script:Mail)
    $list = if ($Type -eq 'All') { @($Mail.To) + @($Mail.Cc) + @($Mail.Bcc) } else { @($Mail.$Type) }
    foreach ($a in $list) { if ($a) { if ($AddressOnly) { $a.Address } else { $a } } }
}

function Get-MailSubject {
    <#
    .SYNOPSIS
        The subject (decoded, umlauts included).
    .EXAMPLE
        $subject = Get-MailSubject
    .EXAMPLE
        # subject without "RE:", "AW:", "FW:", "WG:" prefixes
        (Get-MailSubject) -replace '^((RE|AW|FW|FWD|WG|SV|VS)\s*:\s*)+', ''
    #>
    param([object]$Mail = $script:Mail)
    $Mail.Subject
}

function Get-MailBody {
    <#
    .SYNOPSIS
        The body as plain text (default) or as HTML (-Html).
    .DESCRIPTION
        Text: the text part of the mail; if there is only HTML, its text. -Html: '' if the mail has no HTML part.
    .EXAMPLE
        $text = Get-MailBody
    .EXAMPLE
        # save the HTML body as a file
        Get-MailBody -Html | Set-Content -Encoding UTF8 (Join-Path $JobDir 'body.html')
    .EXAMPLE
        # first 5 lines of the text
        (Get-MailBody) -split "`r?`n" | Select-Object -First 5
    #>
    param([switch]$Html, [object]$Mail = $script:Mail)
    if ($Html) { $Mail.HtmlBody } else { $Mail.TextBody }
}

function Get-MailHeader {
    <#
    .SYNOPSIS
        Header lines of the mail (decoded).
    .DESCRIPTION
        With an exact name: the value(s) as text (a header may occur several times, e.g. Received).
        With a wildcard name ('X-*') or without a name: objects with .Name and .Value.
    .EXAMPLE
        Get-MailHeader 'Message-ID'
    .EXAMPLE
        Get-MailHeader 'X-*'                       # all X- headers with name and value
    .EXAMPLE
        @(Get-MailHeader 'Received').Count         # number of mail servers on the way
    .EXAMPLE
        Get-MailHeader | Format-Table -AutoSize    # all headers
    #>
    param([Parameter(Position = 0)][string]$Name = '*', [object]$Mail = $script:Mail)
    $hits = @($Mail.Headers | Where-Object { $_.Name -like $Name })
    if ([WildcardPattern]::ContainsWildcardCharacters($Name)) { $hits } else { foreach ($h in $hits) { $h.Value } }
}

function Get-MailAttachment {
    <#
    .SYNOPSIS
        Attachments of the mail, optionally filtered.
    .DESCRIPTION
        Each attachment: FileName, ContentType, Size (bytes), IsInline (image in the body), ContentId,
        IsMail (an attached mail .eml), EmbeddedIn, Bytes (the content).
        -Name and -ContentType take wildcards (several names possible). -ExcludeInline leaves out images
        of the body (logos, signatures). -IncludeEmbeddedMails also returns the attachments of attached mails.
    .EXAMPLE
        Get-MailAttachment | Format-Table FileName, ContentType, Size
    .EXAMPLE
        Get-MailAttachment '*.pdf', '*.xml'
    .EXAMPLE
        Get-MailAttachment -ContentType 'image/*' -ExcludeInline -MinSize 20KB
    .EXAMPLE
        # check the content: a PDF really starts with %PDF
        foreach ($a in Get-MailAttachment '*.pdf') {
            if ([Text.Encoding]::ASCII.GetString($a.Bytes, 0, [Math]::Min(4, $a.Size)) -ne '%PDF') { Write-Log "$($a.FileName) is no PDF" -Level WARN }
        }
    .EXAMPLE
        # SHA-256 of every attachment
        foreach ($a in Get-MailAttachment) {
            $hash = [BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($a.Bytes)) -replace '-'
            Write-Log "$($a.FileName)  $hash"
        }
    #>
    param(
        [Parameter(Position = 0)][string[]]$Name = @('*'),
        [string]$ContentType = '*',
        [switch]$ExcludeInline,
        [switch]$IncludeEmbeddedMails,
        [long]$MinSize = 0,
        [object]$Mail = $script:Mail
    )
    $list = @($Mail.Attachments)
    if ($IncludeEmbeddedMails -and $Mail.Root) { $list = @(Get-MimeAttachmentList $Mail.Root -IncludeEmbeddedMails) }
    foreach ($a in $list) {
        if ($ExcludeInline -and $a.IsInline) { continue }
        if ($a.Size -lt $MinSize -or $a.ContentType -notlike $ContentType) { continue }
        foreach ($n in $Name) { if ($a.FileName -like $n) { $a; break } }
    }
}

function Save-MailAttachment {
    <#
    .SYNOPSIS
        Saves attachments in a folder (created if missing) and returns the saved files.
    .DESCRIPTION
        Without -Attachment / pipeline input: all attachments of the mail. File names are cleaned
        (no path parts, no invalid characters). -IfExists: Rename (default, "name (2).pdf"), Overwrite or Skip.
        -FileName gives the file a name of your own (for a single attachment).
        A relative folder is relative to the job folder.
    .EXAMPLE
        Save-MailAttachment 'D:\Inbox'                                  # all attachments
    .EXAMPLE
        Get-MailAttachment '*.pdf' -ExcludeInline | Save-MailAttachment 'D:\Invoices' -IfExists Skip
    .EXAMPLE
        # folder per month and sender, file name with date
        $folder = Join-Path 'D:\Archive' ('{0:yyyy-MM}\{1}' -f (Get-Date), (Get-SafeFileName (Get-MailSender -AddressOnly)))
        foreach ($a in Get-MailAttachment -ExcludeInline) {
            Save-MailAttachment $folder -Attachment $a -FileName ('{0:yyyyMMdd-HHmm}_{1}' -f (Get-Date), $a.FileName)
        }
    .EXAMPLE
        # save, then hand the file to another program
        $files = Get-MailAttachment '*.csv' | Save-MailAttachment $JobDir
        foreach ($f in $files) { & 'C:\Tools\import.exe' --file $f.FullName; if ($LASTEXITCODE) { throw "import failed: $($f.Name)" } }
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory, Position = 0)][string]$Destination,
        [Parameter(ValueFromPipeline)][object[]]$Attachment,
        [string]$FileName,
        [ValidateSet('Rename', 'Overwrite', 'Skip')][string]$IfExists = 'Rename',
        [object]$Mail = $script:Mail
    )
    begin {
        $folder = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Destination)
        if (-not (Test-Path -LiteralPath $folder)) { New-Item -ItemType Directory -Path $folder -Force | Out-Null }
        $save = {
            param($a)
            $name = if ($FileName) { $FileName } else { $a.FileName }
            $name = Get-SafeFileName $name ('attachment' + (Get-MimeExtension $a.ContentType))
            $target = Join-Path $folder $name
            if (Test-Path -LiteralPath $target) {
                if ($IfExists -eq 'Skip') { Write-Log "exists, skipped: $target"; return }
                if ($IfExists -eq 'Rename') {
                    $base = [IO.Path]::GetFileNameWithoutExtension($name)
                    $ext = [IO.Path]::GetExtension($name)
                    $i = 2
                    do { $target = Join-Path $folder ('{0} ({1}){2}' -f $base, $i, $ext); $i++ } while (Test-Path -LiteralPath $target)
                }
            }
            [IO.File]::WriteAllBytes($target, [byte[]]$a.Bytes)
            Get-Item -LiteralPath $target
        }
    }
    process { foreach ($a in $Attachment) { if ($a) { & $save $a } } }
    end {
        if (-not $PSBoundParameters.ContainsKey('Attachment') -and -not $MyInvocation.ExpectingInput) {
            foreach ($a in @($Mail.Attachments)) { & $save $a }
        }
    }
}

function Find-MailContent {
    <#
    .SYNOPSIS
        Searches the mail and returns every hit: Field, Pattern, Value (the found text), Groups (regex groups).
    .DESCRIPTION
        -In: Subject, Body (default: both), HtmlBody, From, To, Cc, Recipients, Headers ("Name: Value" per line),
        AttachmentNames or All. Patterns are regular expressions (case-insensitive, ^ and $ per line);
        -Wildcard: * and ? on the whole value (e.g. '*invoice*'); -SimpleMatch: plain text.
        -First: only the first hit.
    .EXAMPLE
        # extract an order number "Order 4711" / "Bestellung: 4711"
        $hit = Find-MailContent '(Order|Bestellung)\D{0,3}(?<nr>\d{4,})' -First
        if ($hit) { $orderNo = $hit.Groups['nr'] }
    .EXAMPLE
        # all e-mail addresses in the body
        (Find-MailContent '[\w.+-]+@[\w-]+(\.[\w-]+)+' -In Body).Value | Sort-Object -Unique
    .EXAMPLE
        # an amount like "Total: 1.234,56 EUR" (check for a hit first - without one there are no Groups)
        $hit = Find-MailContent 'Total:\s*(?<sum>[\d.,]+)\s*EUR' -First
        $amount = if ($hit) { [decimal]::Parse($hit.Groups['sum'], [Globalization.CultureInfo]'de-DE') } else { 0 }
    #>
    param(
        [Parameter(Mandatory, Position = 0)][string[]]$Pattern,
        [ValidateSet('Subject', 'Body', 'HtmlBody', 'From', 'To', 'Cc', 'Recipients', 'Headers', 'AttachmentNames', 'All')]
        [string[]]$In = @('Subject', 'Body'),
        [switch]$Wildcard,
        [switch]$SimpleMatch,
        [switch]$CaseSensitive,
        [switch]$First,
        [object]$Mail = $script:Mail
    )
    $fields = $In
    if ($In -contains 'All') { $fields = 'Subject', 'Body', 'HtmlBody', 'From', 'Recipients', 'Headers', 'AttachmentNames' }
    $regexOptions = [Text.RegularExpressions.RegexOptions]::Multiline
    if (-not $CaseSensitive) { $regexOptions = $regexOptions -bor [Text.RegularExpressions.RegexOptions]::IgnoreCase }
    $wildOptions = if ($CaseSensitive) { [Management.Automation.WildcardOptions]::None } else { [Management.Automation.WildcardOptions]::IgnoreCase }
    $comparison = if ($CaseSensitive) { [StringComparison]::Ordinal } else { [StringComparison]::OrdinalIgnoreCase }
    foreach ($field in $fields) {
        foreach ($value in @(Get-MailFieldValue $Mail $field)) {
            if ([string]::IsNullOrEmpty($value)) { continue }
            foreach ($p in $Pattern) {
                if ($Wildcard) {
                    if ([WildcardPattern]::new($p, $wildOptions).IsMatch($value)) {
                        [pscustomobject]@{ Field = $field; Pattern = $p; Value = $value; Groups = @{} }
                        if ($First) { return }
                    }
                }
                elseif ($SimpleMatch) {
                    $i = $value.IndexOf($p, $comparison)
                    if ($i -ge 0) {
                        [pscustomobject]@{ Field = $field; Pattern = $p; Value = $value.Substring($i, $p.Length); Groups = @{} }
                        if ($First) { return }
                    }
                }
                else {
                    $re = [regex]::new($p, $regexOptions)
                    foreach ($m in $re.Matches($value)) {
                        $groups = @{}
                        foreach ($g in $re.GetGroupNames()) { $groups[$g] = $m.Groups[$g].Value }
                        [pscustomobject]@{ Field = $field; Pattern = $p; Value = $m.Value; Groups = $groups }
                        if ($First) { return }
                    }
                }
            }
        }
    }
}

function Test-MailContent {
    <#
    .SYNOPSIS
        $true if a pattern is found in the mail (see Find-MailContent for -In, -Wildcard, -SimpleMatch).
    .DESCRIPTION
        Several patterns: $true if one of them matches; with -All only if every pattern matches.
    .EXAMPLE
        if (Test-MailContent 'invoice|rechnung' -In Subject) { ... }
    .EXAMPLE
        if (Test-MailContent '*urgent*' -Wildcard -In Subject, Body) { ... }
    .EXAMPLE
        if (Test-MailContent 'order', 'confirmed' -All) { ... }           # both words somewhere
    .EXAMPLE
        if (Test-MailContent 'X-Spam-Flag: YES' -SimpleMatch -In Headers) { exit 0 }   # ignore spam
    .EXAMPLE
        if (Test-MailContent '\.(exe|js|vbs|scr)$' -In AttachmentNames) { throw 'dangerous attachment' }
    #>
    param(
        [Parameter(Mandatory, Position = 0)][string[]]$Pattern,
        [ValidateSet('Subject', 'Body', 'HtmlBody', 'From', 'To', 'Cc', 'Recipients', 'Headers', 'AttachmentNames', 'All')]
        [string[]]$In = @('Subject', 'Body'),
        [switch]$Wildcard,
        [switch]$SimpleMatch,
        [switch]$CaseSensitive,
        [switch]$All,
        [object]$Mail = $script:Mail
    )
    $options = @{ In = $In; Wildcard = $Wildcard; SimpleMatch = $SimpleMatch; CaseSensitive = $CaseSensitive; Mail = $Mail; First = $true }
    if ($All) {
        foreach ($p in $Pattern) { if (-not (Find-MailContent -Pattern $p @options)) { return $false } }
        return $true
    }
    return [bool](Find-MailContent -Pattern $Pattern @options)
}

function Test-MailHeader {
    <#
    .SYNOPSIS
        $true if the header exists (without -Pattern) or one of its values matches the pattern.
    .DESCRIPTION
        -Name may contain wildcards. Pattern: regex (case-insensitive), -Wildcard or -SimpleMatch.
    .EXAMPLE
        if (Test-MailHeader 'X-Priority' '^1') { Write-Log 'high priority' }
    .EXAMPLE
        if (Test-MailHeader 'Auto-Submitted' 'auto-*' -Wildcard) { exit 0 }     # no answers to auto replies
    .EXAMPLE
        if (-not (Test-MailHeader 'Authentication-Results' 'dmarc=pass')) { throw 'DMARC not passed' }
    .EXAMPLE
        if (Test-MailHeader 'List-Id') { Write-Log 'newsletter / mailing list' }
    #>
    param(
        [Parameter(Mandatory, Position = 0)][string]$Name,
        [Parameter(Position = 1)][string]$Pattern,
        [switch]$Wildcard,
        [switch]$SimpleMatch,
        [switch]$CaseSensitive,
        [object]$Mail = $script:Mail
    )
    $values = @($Mail.Headers | Where-Object { $_.Name -like $Name } | ForEach-Object Value)
    if (-not $PSBoundParameters.ContainsKey('Pattern')) { return $values.Count -gt 0 }
    foreach ($v in $values) {
        if ($Wildcard) { if ($CaseSensitive) { if ($v -clike $Pattern) { return $true } } elseif ($v -like $Pattern) { return $true } }
        elseif ($SimpleMatch) {
            $c = if ($CaseSensitive) { [StringComparison]::Ordinal } else { [StringComparison]::OrdinalIgnoreCase }
            if ($v.IndexOf($Pattern, $c) -ge 0) { return $true }
        }
        elseif ($CaseSensitive) { if ($v -cmatch $Pattern) { return $true } }
        elseif ($v -match $Pattern) { return $true }
    }
    return $false
}

function Get-MailParam {
    <#
    .SYNOPSIS
        A parameter of the MailRouter rule ("params") or of the script call - or the default.
    .EXAMPLE
        $target = Get-MailParam 'target' 'D:\Inbox'
    .EXAMPLE
        if ((Get-MailParam 'dryrun' 'no') -eq 'yes') { Write-Log 'test mode - nothing is saved'; exit 0 }
    .EXAMPLE
        $MailParams.GetEnumerator() | Sort-Object Name | ForEach-Object { Write-Log "$($_.Name) = $($_.Value)" }
    #>
    param([Parameter(Mandatory, Position = 0)][string]$Name, [Parameter(Position = 1)][string]$Default = '')
    if ($script:MailParams.ContainsKey($Name) -and "$($script:MailParams[$Name])" -ne '') { [string]$script:MailParams[$Name] } else { $Default }
}

function Get-SafeFileName {
    <#
    .SYNOPSIS
        Turns any text (subject, sender, attachment name) into a valid file / folder name.
    .EXAMPLE
        Get-SafeFileName 'RE: Order 4711 / urgent?'       # "RE_ Order 4711 _ urgent_"
    .EXAMPLE
        $file = Join-Path 'D:\Mails' ((Get-SafeFileName (Get-MailSubject)) + '.eml'); Copy-Item $Eml $file
    #>
    param([Parameter(Position = 0)][AllowEmptyString()][string]$Name, [Parameter(Position = 1)][string]$Fallback = 'unnamed')
    $invalid = [IO.Path]::GetInvalidFileNameChars()
    $chars = foreach ($c in "$Name".ToCharArray()) { if ($invalid -contains $c -or [int]$c -lt 32) { '_' } else { $c } }
    $n = (-join $chars).Trim().TrimEnd('.').Trim()
    if ($n -match '^(CON|PRN|AUX|NUL|COM\d|LPT\d)(\..*)?$') { $n = '_' + $n }
    if (-not $n -or $n -match '^\.+$') { $n = $Fallback }
    if ($n.Length -gt 150) {
        $ext = [IO.Path]::GetExtension($n)
        if ($ext.Length -gt 20) { $ext = '' }
        $n = $n.Substring(0, 150 - $ext.Length) + $ext
    }
    $n
}

function Write-Log {
    <#
    .SYNOPSIS
        Writes a line with time and level to the output of the job (stdout.txt; ERROR to stderr.txt).
        MailRouter shows the end of the output in its log.
    .EXAMPLE
        Write-Log "saved $($files.Count) file(s)"
    .EXAMPLE
        Write-Log 'no attachment found' -Level WARN
    #>
    param([Parameter(Mandatory, Position = 0)][AllowEmptyString()][string]$Text, [ValidateSet('INFO', 'WARN', 'ERROR')][string]$Level = 'INFO')
    $line = '{0} [{1}] {2}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Level, $Text
    if ($Level -eq 'ERROR') { [Console]::Error.WriteLine($line) } else { [Console]::Out.WriteLine($line) }
}


# =====================================================================================================
#  Collect the values: parameters -> MRX_* environment variables -> mail.json
# =====================================================================================================
$envNames = [ordered]@{ Eml = 'EML'; Json = 'JSON'; JobDir = 'JOB_DIR'; JobId = 'JOB_ID'; Client = 'CLIENT'
    Command = 'COMMAND'; Subject = 'SUBJECT'; Sender = 'SENDER'; SenderName = 'SENDER_NAME'; Rule = 'RULE'
    Mailbox = 'MAILBOX'; Received = 'RECEIVED'; MessageId = 'MESSAGE_ID'; Link = 'LINK'; Message = 'MESSAGE'
}
foreach ($k in $envNames.Keys) {
    if (-not (Get-Variable -Name $k -ValueOnly)) {
        $v = [Environment]::GetEnvironmentVariable('MRX_' + $envNames[$k])
        if ($v) { Set-Variable -Name $k -Value $v }
    }
}
$MailJson = $null
if ($Json -and (Test-Path -LiteralPath $Json)) {
    $MailJson = Get-Content -LiteralPath $Json -Raw -Encoding UTF8 | ConvertFrom-Json
    $jsonNames = @{ Subject = 'subject'; Sender = 'sender'; SenderName = 'sender_name'; Rule = 'rule'; Mailbox = 'mailbox'
        Received = 'received'; MessageId = 'internet_message_id'; Link = 'link'; Message = 'message'
    }
    foreach ($k in $jsonNames.Keys) {
        if (-not (Get-Variable -Name $k -ValueOnly) -and $MailJson.mail.($jsonNames[$k])) { Set-Variable -Name $k -Value ([string]$MailJson.mail.($jsonNames[$k])) }
    }
    if (-not $JobId) { $JobId = [string]$MailJson.job_id }
    if (-not $Client) { $Client = [string]$MailJson.client }
    if (-not $Command) { $Command = [string]$MailJson.command }
    if (-not $Eml -and $MailJson.eml) { $Eml = [string]$MailJson.eml }
    if (-not $JobDir) { $JobDir = Split-Path -Parent (Resolve-Path -LiteralPath $Json).ProviderPath }
}
if (-not $JobDir) { $JobDir = (Get-Location).ProviderPath }

# parameters of the MailRouter rule (mail.json, otherwise MRX_PARAM_*), then extra script arguments
$MailParams = @{}
if ($MailJson -and $MailJson.params) {
    foreach ($p in $MailJson.params.PSObject.Properties) { $MailParams[$p.Name] = [string]$p.Value }
}
else {
    foreach ($e in Get-ChildItem Env:MRX_PARAM_*) { $MailParams[$e.Name.Substring(10)] = $e.Value }
}
for ($i = 0; $i -lt $args.Count; $i++) {
    $a = [string]$args[$i]
    if ($a -match '^-([A-Za-z_][\w]*):(.*)$') {
        $value = $Matches[2]
        if ($value -eq '' -and $i + 1 -lt $args.Count) { $i++; $value = [string]$args[$i] }
        $MailParams[$Matches[1]] = $value
    }
    elseif ($a -match '^-([A-Za-z_][\w]*)$') {
        $key = $Matches[1]
        if ($i + 1 -lt $args.Count -and ([string]$args[$i + 1]) -notmatch '^-[A-Za-z_]') { $i++; $MailParams[$key] = [string]$args[$i] }
        else { $MailParams[$key] = 'true' }
    }
}

# the mail
if ($Eml -and (Test-Path -LiteralPath $Eml)) {
    $Mail = Read-MailFile $Eml
}
else {
    $Mail = New-MailFromMetadata
    if (-not $Eml) { Write-Log 'no .eml received (rule with send_eml: false?) - attachments and headers are not available' -Level WARN }
}


# >>> YOUR LOGIC ======================================================================================
#  Everything above prepared $Mail, $MailParams and the functions. Write your code here.
#  Uncomment and adapt one of the examples, or write your own. "throw" or "exit 1" = failure in MailRouter.
# =====================================================================================================
try {
    Write-Log ("Mail '{0}' from {1}, {2} attachment(s), rule '{3}'" -f $Mail.Subject, $Mail.From, @($Mail.Attachments).Count, $Rule)

    # --- Example 1: save the PDF attachments of invoices into the folder of the rule parameter "target"
    # if (Test-MailContent 'invoice|rechnung' -In Subject, AttachmentNames) {
    #     $files = Get-MailAttachment '*.pdf' -ExcludeInline | Save-MailAttachment (Get-MailParam 'target' 'D:\Invoices')
    #     Write-Log "saved: $(($files | ForEach-Object Name) -join ', ')"
    # }

    # --- Example 2: archive the complete mail per sender and month
    # if ($Mail.HasEml) {
    #     $folder = Join-Path 'D:\MailArchive' ('{0}\{1:yyyy-MM}' -f (Get-SafeFileName (Get-MailSender -AddressOnly)), (Get-Date))
    #     New-Item -ItemType Directory -Force $folder | Out-Null
    #     Copy-Item $Eml (Join-Path $folder ('{0:yyyyMMdd-HHmmss} {1}.eml' -f (Get-Date), (Get-SafeFileName $Mail.Subject)))
    # }

    # --- Example 3: only mails from one domain, extract a ticket number and call another program
    # if ((Get-MailSender -AddressOnly) -notlike '*@customer.example') { Write-Log 'other sender - nothing to do'; exit 0 }
    # $hit = Find-MailContent 'Ticket\s*#?(?<nr>\d+)' -First
    # if (-not $hit) { throw 'no ticket number in the mail' }
    # & 'C:\Tools\Ticket\update.exe' --ticket $hit.Groups['nr'] --text (Get-MailBody)
    # if ($LASTEXITCODE -ne 0) { throw "update.exe failed with exit code $LASTEXITCODE" }

    # --- Example 4: write a CSV line per mail
    # [pscustomobject]@{ Received = $Mail.Date; From = (Get-MailSender -AddressOnly); Subject = $Mail.Subject
    #     Attachments = (Get-MailAttachment -ExcludeInline | ForEach-Object FileName) -join '; ' } |
    #     Export-Csv 'D:\Reports\mails.csv' -Append -NoTypeInformation -Encoding UTF8 -Delimiter ';'

    exit 0
}
catch {
    Write-Log "failed: $($_.Exception.Message) (line $($_.InvocationInfo.ScriptLineNumber))" -Level ERROR
    exit 1
}
# <<< END OF YOUR LOGIC ===============================================================================
