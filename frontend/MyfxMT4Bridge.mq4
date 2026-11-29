#property strict
#property description "Myfx MT4 demo chart and account bridge"

input string ServerUrl = "http://127.0.0.1";
input string ConnectionKey = "";
input int BrokerUtcOffsetMinutes = 0;

string baseUrl;
uint lastCatalog = 0;

string JsonString(string value)
{
   StringReplace(value, "\\", "\\\\");
   StringReplace(value, "\"", "\\\"");
   StringReplace(value, "\r", " ");
   StringReplace(value, "\n", " ");
   StringReplace(value, "\t", " ");
   return "\"" + value + "\"";
}

bool Request(string method, string path, string body, string &reply)
{
   char data[], result[];
   string responseHeaders;
   if(StringLen(body) > 0)
   {
      int copied = StringToCharArray(body, data, 0, WHOLE_ARRAY, CP_UTF8);
      if(copied <= 1) return false;
      ArrayResize(data, copied - 1);
   }
   ResetLastError();
   string headers = "Content-Type: application/json\r\nX-Bridge-Token: " + ConnectionKey + "\r\n";
   int status = WebRequest(method, baseUrl + "/api/v1/mt4/" + path, headers, 2500, data, result, responseHeaders);
   if(status != 200)
   {
      if(status == -1) Print("Myfx: WebRequest failed. Check the allowed URL and server. MT4 error ", GetLastError());
      else Print("Myfx: ", path, " returned HTTP ", status);
      return false;
   }
   reply = CharArrayToString(result, 0, WHOLE_ARRAY, CP_UTF8);
   return true;
}

bool ValidSymbol(string symbol)
{
   string allowed = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._/!+-#$&=";
   int length = StringLen(symbol);
   if(length < 1 || length > 32) return false;
   for(int index = 0; index < length; index++)
      if(StringFind(allowed, StringSubstr(symbol, index, 1)) < 0) return false;
   return true;
}

bool PublishCatalog()
{
   string body = "{\"bridge_id\":\"managed-mt4\",\"instruments\":[";
   string separator = "";
   for(int index = 0; index < SymbolsTotal(true); index++)
   {
      string symbol = SymbolName(index, true);
      if(!ValidSymbol(symbol)) continue;
      string path = SymbolInfoString(symbol, SYMBOL_PATH);
      int folderLength = StringLen(path) - StringLen(symbol) - 1;
      string folder = folderLength > 0 ? StringSubstr(path, 0, MathMin(160, folderLength)) : "Other";
      body += separator + "{\"symbol\":" + JsonString(symbol)
           + ",\"folder\":" + JsonString(folder)
           + ",\"description\":" + JsonString(StringSubstr(SymbolInfoString(symbol, SYMBOL_DESCRIPTION), 0, 200)) + "}";
      separator = ",";
   }
   string reply;
   return Request("POST", "symbols", body + "]}", reply);
}

void PublishChart(string symbol, string frame)
{
   ENUM_TIMEFRAMES period = PERIOD_CURRENT;
   if(frame == "M1") period = PERIOD_M1;
   if(frame == "M5") period = PERIOD_M5;
   if(frame == "M15") period = PERIOD_M15;
   if(frame == "H1") period = PERIOD_H1;
   if(period == PERIOD_CURRENT || !ValidSymbol(symbol) || !SymbolSelect(symbol, true)) return;

   MqlRates rates[];
   int count = CopyRates(symbol, period, 0, 100, rates);
   if(count <= 0) return;  // The terminal requests chart history and will retry on the next timer.
   int digits = (int)SymbolInfoInteger(symbol, SYMBOL_DIGITS);
   string bars = "", separator = "";
   int offset = BrokerUtcOffsetMinutes * 60;
   for(int index = 0; index < count; index++)
   {
      if(rates[index].time <= 0 || rates[index].low <= 0) continue;
      bars += separator + "{\"time\":" + IntegerToString((long)rates[index].time - offset)
           + ",\"open\":" + DoubleToString(rates[index].open, digits)
           + ",\"high\":" + DoubleToString(rates[index].high, digits)
           + ",\"low\":" + DoubleToString(rates[index].low, digits)
           + ",\"close\":" + DoubleToString(rates[index].close, digits) + "}";
      separator = ",";
   }
   if(bars == "") return;

   MqlTick tick;
   bool quoted = SymbolInfoTick(symbol, tick) && tick.bid > 0 && tick.ask >= tick.bid;
   string bid = quoted ? DoubleToString(tick.bid, digits) : "null";
   string ask = quoted ? DoubleToString(tick.ask, digits) : "null";
   string quoteTime = quoted && tick.time > 0 ? IntegerToString((long)tick.time - offset) : "null";
   string body = "{\"bridge_id\":\"managed-mt4\",\"symbol\":" + JsonString(symbol)
              + ",\"timeframe\":" + JsonString(frame) + ",\"price_digits\":" + IntegerToString(digits)
              + ",\"observed_at\":" + IntegerToString((long)TimeGMT()) + ",\"quote_at\":" + quoteTime
              + ",\"bid\":" + bid + ",\"ask\":" + ask + ",\"candles\":[" + bars + "]}";
   string reply;
   Request("POST", "market", body, reply);
}

int OnInit()
{
   baseUrl = ServerUrl;
   while(StringLen(baseUrl) > 0 && StringSubstr(baseUrl, StringLen(baseUrl)-1) == "/")
      baseUrl = StringSubstr(baseUrl, 0, StringLen(baseUrl)-1);
   if(StringLen(ConnectionKey) < 32 ||
      (baseUrl != "http://127.0.0.1" && baseUrl != "http://localhost" && StringFind(baseUrl, "https://") != 0) ||
      MathAbs(BrokerUtcOffsetMinutes) > 840)
   {
      Print("Myfx: enter your connection key, local or HTTPS server URL, and broker UTC offset.");
      return INIT_PARAMETERS_INCORRECT;
   }
   if(!EventSetTimer(5)) return INIT_FAILED;
   return INIT_SUCCEEDED;
}

void OnDeinit(const int reason)
{
   EventKillTimer();
   Comment("");
}

void OnTimer()
{
   bool connected = TerminalInfoInteger(TERMINAL_CONNECTED) != 0;
   long mode = AccountInfoInteger(ACCOUNT_TRADE_MODE);
   bool demo = connected && mode == ACCOUNT_TRADE_MODE_DEMO;
   string accountMode = !connected ? "UNKNOWN" : demo ? "DEMO"
                      : mode == ACCOUNT_TRADE_MODE_REAL ? "REAL" : "CONTEST";
   string body = "{\"bridge_id\":\"managed-mt4\",\"terminal_name\":\"MetaTrader 4\","
               + "\"connected\":" + (demo ? "true" : "false") + ",\"account_trade_mode\":"
               + JsonString(accountMode);
   if(demo && StringFind(ConnectionKey, "personal-") != 0)
      body += ",\"account_server\":" + JsonString(StringSubstr(AccountInfoString(ACCOUNT_SERVER), 0, 120))
            + ",\"account_currency\":" + JsonString(StringSubstr(AccountInfoString(ACCOUNT_CURRENCY), 0, 12))
            + ",\"account_balance\":" + DoubleToString(MathMax(0, AccountInfoDouble(ACCOUNT_BALANCE)), 2)
            + ",\"account_equity\":" + DoubleToString(MathMax(0, AccountInfoDouble(ACCOUNT_EQUITY)), 2);
   string reply;
   if(!Request("POST", "heartbeat", body + "}", reply))
   {
      Comment("Myfx MT4: check the connection settings (Experts tab).");
      return;
   }
   if(!demo)
   {
      lastCatalog = 0;
      Comment("Myfx MT4: sign in to a demo account.");
      return;
   }
   Comment("Myfx MT4: connected for chart data.");
   uint current = GetTickCount();
   if((lastCatalog == 0 || current - lastCatalog >= 60000) && PublishCatalog()) lastCatalog = current;
   if(!Request("GET", "watch", "", reply) || reply == "") return;
   string requests[];
   int count = StringSplit(reply, 10, requests);
   for(int index = 0; index < count; index++)
   {
      int split = StringFind(requests[index], "|");
      if(split > 0) PublishChart(StringSubstr(requests[index], 0, split), StringSubstr(requests[index], split+1));
   }
}
