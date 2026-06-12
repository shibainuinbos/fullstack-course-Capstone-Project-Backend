import os
import json
import httpx
from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel
from typing import List, Optional
from sqlalchemy.orm import Session

from database import get_db
from models import Player, GameLog
from schemas import Card

router = APIRouter(prefix="/ai", tags=["AI Advisor"])

class AdviceRequest(BaseModel):
    player_hand: List[Card]
    dealer_hand: List[Card]
    player_id: Optional[int] = None

class AdviceResponse(BaseModel):
    action: str  # "HIT", "STAND", "DOUBLE", "SPLIT"
    explanation: str

class ChatMessage(BaseModel):
    role: str  # "user" or "assistant"
    content: str

class ChatRequest(BaseModel):
    messages: List[ChatMessage]
    player_id: int

class ChatResponse(BaseModel):
    response: str

# Gemini API call helper
async def call_gemini(prompt: str, system_instruction: Optional[str] = None, json_mode: bool = False) -> str:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("GEMINI_API_KEY environment variable is missing.")

    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    
    payload = {
        "contents": [
            {
                "parts": [{"text": prompt}]
            }
        ]
    }

    if system_instruction:
        payload["systemInstruction"] = {
            "parts": [{"text": system_instruction}]
        }

    if json_mode:
        payload["generationConfig"] = {
            "responseMimeType": "application/json"
        }

    async with httpx.AsyncClient() as client:
        response = await client.post(url, json=payload, timeout=12.0)
        if response.status_code != 200:
            raise HTTPException(
                status_code=response.status_code, 
                detail=f"Gemini API returned status {response.status_code}: {response.text}"
            )
        data = response.json()
        try:
            return data["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError):
            raise ValueError(f"Malformed Gemini API response: {data}")


@router.post("/advice", response_model=AdviceResponse)
async def get_blackjack_advice(req: AdviceRequest, db: Session = Depends(get_db)):
    """
    Analyzes current game state and recommends the best strategic move.
    """
    if not req.player_hand or not req.dealer_hand:
        raise HTTPException(status_code=400, detail="Hands must contain cards")

    # Helper function to compute hand total with soft Aces
    def calculate_score(cards: List[Card]):
        tot = sum(c.score for c in cards)
        aces = sum(1 for c in cards if c.value == "A")
        while tot > 21 and aces > 0:
            tot -= 10
            aces -= 1
        return tot

    p_score = calculate_score(req.player_hand)
    
    # Dealer shows first card
    dealer_upcard = req.dealer_hand[0]
    d_up = f"{dealer_upcard.value}{dealer_upcard.suit}"
    
    p_cards = ", ".join([f"{c.value}{c.suit}" for c in req.player_hand])
    
    system_instruction = (
        "You are an expert Blackjack advisor. Analyze the game state and recommend the optimal move "
        "based on basic strategy. Return a strict JSON response containing ONLY the following keys:\n"
        "- 'action': 'HIT', 'STAND', 'DOUBLE', or 'SPLIT' (in capital letters)\n"
        "- 'explanation': A single sentence explaining why this move is optimal."
    )

    prompt = (
        f"Game state:\n"
        f"- Player hand cards: [{p_cards}] (Total Value: {p_score})\n"
        f"- Dealer's face-up upcard: {d_up}\n"
        f"Determine the mathematically best option (HIT, STAND, DOUBLE, or SPLIT)."
    )

    try:
        response_text = await call_gemini(prompt, system_instruction=system_instruction, json_mode=True)
        result = json.loads(response_text)
        action = str(result.get("action", "HIT")).strip().upper()
        if action not in ["HIT", "STAND", "DOUBLE", "SPLIT"]:
            action = "HIT"
        explanation = result.get("explanation", "Standard strategy advice.")
        return AdviceResponse(action=action, explanation=explanation)
    except Exception as e:
        print("⚠️ Gemini advice failed or timed out. Falling back to Basic Strategy rule engine:", e)
        
        # Hard fallback to Basic Strategy Rule Engine
        action = "HIT"
        explanation = "Falling back to basic strategy table."
        
        d_up_val = dealer_upcard.score
        # Check Split
        if len(req.player_hand) == 2 and req.player_hand[0].value == req.player_hand[1].value:
            card_val = req.player_hand[0].value
            if card_val in ["A", "8"]:
                action = "SPLIT"
                explanation = "Always split Aces and 8s for maximum advantage."
            elif card_val in ["9"] and d_up_val not in [7, 10, 11]:
                action = "SPLIT"
                explanation = "Split 9s against dealer's weak show card."
            elif card_val in ["2", "3", "7"] and d_up_val <= 7:
                action = "SPLIT"
                explanation = "Split low pairs against dealer's weak show card."
            elif card_val in ["6"] and d_up_val <= 6:
                action = "SPLIT"
                explanation = "Split 6s against dealer show cards 2 to 6."
        
        # Check normal decisions if not splitting
        if action != "SPLIT":
            # Is soft hand (contains Ace behaving as 11)
            is_soft = False
            raw_sum = sum(c.score for c in req.player_hand)
            if raw_sum <= 21 and any(c.value == "A" for c in req.player_hand):
                is_soft = True

            if is_soft:
                # Soft hands basic strategy
                if p_score >= 19:
                    action = "STAND"
                    explanation = "Always stand on soft 19 or higher."
                elif p_score == 18:
                    if d_up_val in [2, 7, 8]:
                        action = "STAND"
                        explanation = "Stand on soft 18 against dealer 2, 7, or 8."
                    elif d_up_val in [3, 4, 5, 6] and len(req.player_hand) == 2:
                        action = "DOUBLE"
                        explanation = "Double down on soft 18 against dealer weak cards."
                    else:
                        action = "HIT"
                        explanation = "Hit soft 18 against dealer 9, 10, or Ace."
                else:
                    # Soft 13-17
                    if d_up_val in [5, 6] and len(req.player_hand) == 2:
                        action = "DOUBLE"
                        explanation = f"Double down on soft {p_score} against dealer {d_up_val}."
                    else:
                        action = "HIT"
                        explanation = f"Hit soft {p_score} to improve your hand."
            else:
                # Hard hands basic strategy
                if p_score >= 17:
                    action = "STAND"
                    explanation = f"Stand on hard {p_score}. Risk of busting is too high."
                elif p_score in [12, 13, 14, 15, 16]:
                    if d_up_val <= 6:
                        if p_score == 12 and d_up_val in [2, 3]:
                            action = "HIT"
                            explanation = "Hit hard 12 against dealer 2 or 3."
                        else:
                            action = "STAND"
                            explanation = f"Stand on {p_score} and let the dealer risk busting."
                    else:
                        action = "HIT"
                        explanation = f"Hit on hard {p_score} against dealer show card {d_up_val}."
                elif p_score == 11:
                    action = "DOUBLE" if len(req.player_hand) == 2 else "HIT"
                    explanation = "Always double down on 11 when dealt 2 cards."
                elif p_score == 10:
                    action = "DOUBLE" if len(req.player_hand) == 2 and d_up_val < 10 else "HIT"
                    explanation = "Double down on 10 against dealer 2 through 9."
                elif p_score == 9:
                    action = "DOUBLE" if len(req.player_hand) == 2 and d_up_val in [3, 4, 5, 6] else "HIT"
                    explanation = "Double down on 9 against dealer weak card."
                else:
                    action = "HIT"
                    explanation = f"Hit on low score of {p_score}."

        return AdviceResponse(action=action, explanation=f"[Strategy Engine] {explanation}")


@router.post("/chat", response_model=ChatResponse)
async def chat_with_coach(req: ChatRequest, db: Session = Depends(get_db)):
    """
    Multi-turn conversation chat with a Blackjack coach, context-injected with player profile & match logs.
    """
    player = db.query(Player).filter(Player.id == req.player_id).first()
    if not player:
        raise HTTPException(status_code=404, detail="Player profile not found")

    # Fetch stats & logs
    logs = db.query(GameLog).filter(GameLog.player_id == req.player_id).order_by(GameLog.timestamp.asc()).all()
    total = len(logs)
    
    stats_summary = ""
    recent_history = ""
    win_rate = 0.0

    if total > 0:
        wins = sum(1 for log in logs if log.outcome in ["win", "blackjack"])
        losses = sum(1 for log in logs if log.outcome == "lose")
        pushes = sum(1 for log in logs if log.outcome == "push")
        blackjacks = sum(1 for log in logs if log.outcome == "blackjack")
        net_profit = sum(log.profit for log in logs)
        win_rate = (wins / total) * 100
        
        stats_summary = (
            f"- Total Games Played: {total}\n"
            f"- Wins: {wins} (including {blackjacks} Natural Blackjacks)\n"
            f"- Losses: {losses}\n"
            f"- Pushes: {pushes}\n"
            f"- Win Rate: {win_rate:.1f}%\n"
            f"- Net Profit/Loss: {'+' if net_profit >= 0 else ''}{net_profit} chips\n"
        )
        
        # Last 8 logs for context
        recent_logs = logs[-8:]
        recent_logs.reverse()
        log_lines = []
        for log in recent_logs:
            try:
                p_hand = json.loads(log.player_hand) if isinstance(log.player_hand, str) else log.player_hand
                d_hand = json.loads(log.dealer_hand) if isinstance(log.dealer_hand, str) else log.dealer_hand
                p_cards = ", ".join([f"{c.get('value', '')}{c.get('suit', '')}" for c in p_hand])
                d_cards = ", ".join([f"{c.get('value', '')}{c.get('suit', '')}" for c in d_hand])
            except Exception:
                p_cards = "Unknown"
                d_cards = "Unknown"

            note_str = f" | Note: {log.note}" if log.note else ""
            log_lines.append(
                f"- Game #{log.id}: Outcome={log.outcome.upper()}, Bet={log.bet}, Profit={log.profit}, "
                f"Player Cards={p_cards} (Score {log.player_score}), Dealer Cards={d_cards} (Score {log.dealer_score}){note_str}"
            )
        recent_history = "\n".join(log_lines)
    else:
        stats_summary = "No games played yet. Player is brand new to the tables.\n"
        recent_history = "No history log available."

    system_instruction = (
        "You are 'Royale Coach', an elite, witty, and highly experienced Blackjack Coach and casino dealer. "
        "You help players learn basic strategy, card counting, bankroll management, and analyze their recent play history.\n\n"
        f"You are currently coaching: {player.username}\n"
        f"Player Balance: {player.balance} chips\n\n"
        f"Player's Lifetime Stats:\n{stats_summary}\n"
        f"Player's Recent Games (newest to oldest):\n{recent_history}\n\n"
        "Instructions:\n"
        "- Reference their statistics and recent games when relevant to provide personalized coaching.\n"
        "- Explain basic strategy decisions clearly (e.g. explain why double down is correct on 11, or why to stand on 12 against a 6).\n"
        "- Be encouraging but direct if they made strategic errors (e.g., hitting on a hard 18, standing on a soft 15, etc.).\n"
        "- Keep responses concise, engaging, and formatted in markdown. Use casino emojis (🃏, 🪙, 🎲, 📈) where appropriate."
    )

    # Format history for Gemini API
    formatted_contents = []
    for msg in req.messages:
        role = "user" if msg.role == "user" else "model"
        formatted_contents.append({
            "role": role,
            "parts": [{"text": msg.content}]
        })

    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={os.getenv('GEMINI_API_KEY')}"
        payload = {
            "contents": formatted_contents,
            "systemInstruction": {
                "parts": [{"text": system_instruction}]
            }
        }
        async with httpx.AsyncClient() as client:
            response = await client.post(url, json=payload, timeout=15.0)
            if response.status_code != 200:
                raise ValueError(f"Gemini API returned status {response.status_code}")
            data = response.json()
            reply = data["candidates"][0]["content"]["parts"][0]["text"]
            return ChatResponse(response=reply)
    except Exception as e:
        print("⚠️ Gemini chat failed:", e)
        # Fallback explanation using the data we have
        fallback_msg = (
            f"Hey {player.username}! My digital card counting engine is experiencing a hiccup (Gemini offline). "
            f"However, reviewing your local stats: you have played {total} hands with a win rate of {win_rate:.1f}% "
            f"and a balance of ${player.balance} chips. Keep playing smart, split those Aces, and I'll be back online soon! 🃏"
        )
        return ChatResponse(response=fallback_msg)
