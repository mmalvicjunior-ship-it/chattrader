// Chattrader read-only MetaTrader 4 bridge (MQL4 Expert Advisor).
//
// This EA publishes only market-data snapshots inside its own MQL4\Files
// sandbox. It does NOT read account data, place orders, change positions,
// transfer funds, or accept credentials. Chattrader writes small request files
// and this EA answers with simple JSON files.
//
// Setup:
//   1. Compile this file in MetaEditor and attach it to any MT4 chart.
//   2. Keep the terminal running and the EA enabled ("Allow live trading" is
//      not required because this EA never trades).
//   3. In Chattrader, set CHATTRADER_MT4_BRIDGE_DIR to the terminal's
//      MQL4\Files folder if auto-detection cannot find it (optional).
//   4. Press "Test connection" on the MetaTrader 4 connection card.
//
// Request file:  ct_req_<id>.txt with lines schema, id, type, symbol, ...
// Response file: ct_resp_<id>.json
// Heartbeat:     ct_status.json, ct_symbols.json
//
// This is an educational read-only bridge. Verify it on a demo account before
// using any broker-provided market data.

#property strict

input int StatusSeconds = 2;    // heartbeat refresh interval
input int SymbolsSeconds = 5;   // Market Watch refresh interval
input bool IncludeMarketWatchOnly = true;

datetime lastStatus = 0;
datetime lastSymbols = 0;

void OnInit()
  {
   EventSetTimer(1);
   WriteStatus();
   WriteSymbols();
  }

void OnDeinit(const int reason)
  {
   EventKillTimer();
  }

void OnTimer()
  {
   datetime now = TimeGMT();
   if(now - lastStatus >= StatusSeconds)
     {
      WriteStatus();
      lastStatus = now;
     }
   if(now - lastSymbols >= SymbolsSeconds)
     {
      WriteSymbols();
      lastSymbols = now;
     }
   ProcessRequests();
  }

string JsonEscape(string value)
  {
   StringReplace(value, "\\", "\\\\");
   StringReplace(value, "\"", "\\\"");
   StringReplace(value, "\n", "\\n");
   StringReplace(value, "\r", "\\r");
   StringReplace(value, "\t", "\\t");
   return value;
  }

void WriteFile(string name, string content)
  {
   int handle = FileOpen(name, FILE_WRITE|FILE_TXT|FILE_ANSI);
   if(handle == INVALID_HANDLE) return;
   FileWrite(handle, content);
   FileClose(handle);
  }

string IntegerText(int value)
  {
   return IntegerToString(value);
  }

void WriteStatus()
  {
   int total = SymbolsTotal(IncludeMarketWatchOnly);
   string json = "{\"schema\":1,";
   json += "\"updated_at_epoch\":" + IntegerText((int)TimeGMT()) + ",";
   json += "\"terminal\":\"MetaTrader 4\",";
   json += "\"symbol_count\":" + IntegerText(total) + ",";
   json += "\"market_watch_only\":" + (IncludeMarketWatchOnly ? "true" : "false");
   json += "}";
   WriteFile("ct_status.json", json);
  }

void WriteSymbols()
  {
   int total = SymbolsTotal(IncludeMarketWatchOnly);
   string json = "{\"schema\":1,";
   json += "\"updated_at_epoch\":" + IntegerText((int)TimeGMT()) + ",";
   json += "\"symbols\":[";
   bool first = true;
   for(int i = 0; i < total; i++)
     {
      string name = SymbolName(i, IncludeMarketWatchOnly);
      if(name == "") continue;
      string description = SymbolDescription(name);
      int digits = (int)MarketInfo(name, MODE_DIGITS);
      if(!first) json += ",";
      first = false;
      json += "{\"name\":\"" + JsonEscape(name) + "\",";
      json += "\"description\":\"" + JsonEscape(description) + "\",";
      json += "\"digits\":" + IntegerText(digits) + "}";
     }
   json += "]}";
   WriteFile("ct_symbols.json", json);
  }

int PeriodFromText(string text)
  {
   if(text == "1m")  return PERIOD_M1;
   if(text == "5m")  return PERIOD_M5;
   if(text == "15m") return PERIOD_M15;
   if(text == "30m") return PERIOD_M30;
   if(text == "1h")  return PERIOD_H1;
   if(text == "4h")  return PERIOD_H4;
   if(text == "1d")  return PERIOD_D1;
   if(text == "1wk") return PERIOD_W1;
   if(text == "1mo") return PERIOD_MN1;
   return PERIOD_CURRENT;
  }

void ParseLine(string line, string &key, string &value)
  {
   key = "";
   value = "";
   int separator = StringFind(line, "=");
   if(separator <= 0) return;
   key = StringSubstr(line, 0, separator);
   value = StringSubstr(line, separator + 1);
   StringTrimLeft(key);
   StringTrimRight(key);
   StringTrimLeft(value);
   StringTrimRight(value);
  }

void WriteError(string id, string message)
  {
   if(id == "") return;
   string json = "{\"schema\":1,\"id\":\"" + JsonEscape(id) + "\",";
   json += "\"error\":\"" + JsonEscape(message) + "\"}";
   WriteFile("ct_resp_" + id + ".json", json);
  }

string PriceText(string symbol, double value)
  {
   int digits = (int)MarketInfo(symbol, MODE_DIGITS);
   return DoubleToString(value, digits);
  }

void AnswerRates(string id, string symbol, string timeframeText, int requested)
  {
   int period = PeriodFromText(timeframeText);
   if(period == PERIOD_CURRENT)
     {
      WriteError(id, "Unsupported timeframe " + timeframeText);
      return;
     }
   if(SymbolSelect(symbol, true) == false)
     {
      WriteError(id, "Symbol is unavailable in this terminal");
      return;
     }
   int available = iBars(symbol, period);
   int count = requested;
   if(count > available) count = available;
   if(count < 1)
     {
      WriteError(id, "No history available for that symbol and timeframe");
      return;
     }
   int digits = (int)MarketInfo(symbol, MODE_DIGITS);
   string json = "{\"schema\":1,\"id\":\"" + JsonEscape(id) + "\",";
   json += "\"type\":\"rates\",\"symbol\":\"" + JsonEscape(symbol) + "\",";
   json += "\"timeframe\":\"" + JsonEscape(timeframeText) + "\",";
   json += "\"rates\":[";
   for(int i = 0; i < count; i++)
     {
      int shift = count - 1 - i;
      datetime barTime = iTime(symbol, period, shift);
      double openPrice = iOpen(symbol, period, shift);
      double highPrice = iHigh(symbol, period, shift);
      double lowPrice = iLow(symbol, period, shift);
      double closePrice = iClose(symbol, period, shift);
      double volume = iVolume(symbol, period, shift);
      if(i > 0) json += ",";
      json += "[" + IntegerText((int)barTime) + ",";
      json += DoubleToString(openPrice, digits) + ",";
      json += DoubleToString(highPrice, digits) + ",";
      json += DoubleToString(lowPrice, digits) + ",";
      json += DoubleToString(closePrice, digits) + ",";
      json += DoubleToString(volume, 0) + "]";
     }
   json += "]}";
   WriteFile("ct_resp_" + id + ".json", json);
  }

void AnswerTick(string id, string symbol)
  {
   if(SymbolSelect(symbol, true) == false)
     {
      WriteError(id, "Symbol is unavailable in this terminal");
      return;
     }
   double bid = MarketInfo(symbol, MODE_BID);
   double ask = MarketInfo(symbol, MODE_ASK);
   double last = MarketInfo(symbol, MODE_LAST);
   string json = "{\"schema\":1,\"id\":\"" + JsonEscape(id) + "\",";
   json += "\"type\":\"tick\",\"symbol\":\"" + JsonEscape(symbol) + "\",";
   json += "\"bid\":" + PriceText(symbol, bid) + ",";
   json += "\"ask\":" + PriceText(symbol, ask) + ",";
   json += "\"last\":" + PriceText(symbol, last) + ",";
   json += "\"epoch\":" + IntegerText((int)TimeGMT());
   json += "}";
   WriteFile("ct_resp_" + id + ".json", json);
  }

void ProcessRequest(string file)
  {
   int handle = FileOpen(file, FILE_READ|FILE_TXT|FILE_ANSI);
   if(handle == INVALID_HANDLE) return;
   string id = "";
   string type = "";
   string symbol = "";
   string timeframe = "1m";
   int count = 100;
   while(!FileIsEnding(handle))
     {
      string key = "";
      string value = "";
      ParseLine(FileReadString(handle), key, value);
      if(key == "id") id = value;
      else if(key == "type") type = value;
      else if(key == "symbol") symbol = value;
      else if(key == "timeframe") timeframe = value;
      else if(key == "count") count = (int)StringToInteger(value);
     }
   FileClose(handle);
   FileDelete(file);
   if(id == "") return;
   if(type == "rates") AnswerRates(id, symbol, timeframe, count);
   else if(type == "tick") AnswerTick(id, symbol);
   else WriteError(id, "Unsupported request type");
  }

void ProcessRequests()
  {
   string file = "";
   long handle = FileFindFirst("ct_req_*.txt", file);
   if(handle == INVALID_HANDLE) return;
   int processed = 0;
   while(file != "" && processed < 20)
     {
      ProcessRequest(file);
      processed++;
      file = "";
      if(FileFindNext(handle, file) == false) break;
     }
   FileFindClose(handle);
  }
