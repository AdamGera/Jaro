import Foundation

@MainActor
extension AutocorrectEngine {
    /// The English model stores lowercase words. Its sidecar carries the preferred casing
    /// for words like "iPhone" and "ChatGPT". A saved spelling takes precedence.
    func modelSpelling(of word: String) -> String? {
        let layout = language.rawValue
        let model = contextModel ?? decoder?.model
        guard (model?.language ?? layout) == layout, !word.dropFirst().contains(where: \.isUppercase),
              let spelling = JaroWordList.bundled(layout, "spellings")?.text(of: word.lowercased()) else { return nil }
        if let term = vocabularyTerm(for: word) { return term }
        return ownWords.first(where: { $0.caseInsensitiveCompare(word) == .orderedSame && isOwnSpelling($0) }) ?? spelling
    }

    func modelCandidateSpelling(_ word: String, typed token: String) -> String? {
        guard addsCapitals, !token.dropFirst().contains(where: \.isUppercase) else { return nil }
        if let spelling = modelSpelling(of: word) { return spelling }
        guard let capitalised = nounCapitalised(for: word, typed: token) else { return nil }
        return Self.matchCase(of: token, onto: capitalised)
    }
}
